import hmac
import secrets
import time
from urllib.error import URLError

from flask import Blueprint, abort, current_app, flash, g, jsonify, redirect, request, session, url_for

from .. import huawei
from ..billing import feature_enabled
from ..db import registry
from ..families import generated_username, issue_handoff, needs_account_setup, start_account, start_huawei_setup, take_handoff
from ..identities import IdentityConflict, social_account
from .auth import HANDOFF_COOKIE, _rate_limited, account_destination, normalize_phone
from .identities import begin_oauth, finish_oauth

bp = Blueprint("cloud", __name__)


def _login_result(account):
    if not start_account(account, verified=True):
        abort(403)
    return redirect(account_destination(account))


def _contact_draft(identity):
    draft = {}
    if identity.phone and (phone := normalize_phone(identity.phone)):
        draft.update(phone=phone, phone_verified=identity.phone_verified)
    if identity.email:
        draft.update(email=identity.email, email_verified=identity.email_verified)
    return draft


def _huawei_sign_in(identity):
    account = social_account("huawei", [("questly", "unionid", identity.union_id)], lookup_only=True)
    if account and not needs_account_setup(account):
        return account, None
    if not feature_enabled("registration"):
        raise ValueError("系统暂未开放新账号注册。")
    old = account or {}
    contacts = {kind: old[kind] for kind in ("phone", "email") if old.get(kind)}
    contacts.update({f"{kind}_verified": bool(old.get(f"{kind}_verified_at")) for kind in contacts.copy()})
    contacts.update(_contact_draft(identity))
    return None, {"union_id": identity.union_id, "username": old.get("username") or generated_username(),
                  "contacts": contacts}


@bp.post("/auth/huawei/web")
def web_start():
    if not huawei.enabled("WEB"):
        abort(503)
    if request.form.get("bind") == "yes":
        return redirect(huawei.authorize_url(begin_oauth("huawei", bind=True), include_email=False))
    if g.account:
        return redirect(account_destination(g.account))
    if current_app.config["ACCOUNT_ONBOARDING_V2"]:
        return redirect(huawei.authorize_url(begin_oauth("huawei", bind=False)))
    state = secrets.token_urlsafe(24)
    session["huawei_web"] = {"state": state, "expires": int(time.time()) + 300}
    return redirect(huawei.authorize_url(state))


@bp.get("/auth/huawei/callback")
def web_callback():
    claim = None
    bind_to = None
    if "oauth:huawei" in session:
        claim = finish_oauth("huawei")
        bind_to = claim["account_id"]
    else:
        flow = session.pop("huawei_web", None)
        if (not flow or flow["expires"] <= int(time.time()) or
                not hmac.compare_digest(flow["state"].encode(), request.args.get("state", "").encode("utf-8"))):
            abort(400)
    error = request.args.get("error")
    destination = "parent.account" if bind_to else "auth.parent_login"
    if bind_to and error in ("access_denied", "1107"):
        flash("华为授权已取消。你可以重新发起关联。", "error")
        return redirect(url_for(destination))
    try:
        if error in ("login_required", "interaction_required", "consent_required", "account_selection_required"):
            raise huawei.AuthorizationCodeError("Huawei requires interactive authorization")
        if error:
            raise ValueError("Huawei refused authorization")
        identity = huawei.verified_identity(request.args.get("code"), "WEB", include_contacts=not bind_to)
        if bind_to:
            social_account("huawei", [("questly", "unionid", identity.union_id)], bind_to=bind_to)
        else:
            account, draft = _huawei_sign_in(identity)
    except huawei.AuthorizationCodeError:
        if bind_to and not claim.get("retried"):
            return redirect(huawei.authorize_url(begin_oauth("huawei", bind=True, retried=True), include_email=False))
        flash("华为授权未完成。请重新发起关联。" if bind_to else "华为账号登录未完成，请重试。", "error")
    except IdentityConflict as error:
        flash(str(error), "error")
    except (ValueError, URLError, TimeoutError) as error:
        current_app.logger.warning("Huawei web %s failed (%s)", "binding" if bind_to else "sign-in", type(error).__name__)
        flash("暂时无法验证华为账号。请稍后重试。" if bind_to else "华为账号登录未完成，请重试。", "error")
    else:
        if not bind_to:
            if account:
                return _login_result(account)
            start_huawei_setup(draft)
            return redirect(url_for("auth.account_setup"))
        flash("华为账号已关联。", "success")
    return redirect(url_for(destination))


@bp.post("/auth/huawei/app/exchange")
def app_exchange():
    if not request.is_json or request.headers.get("Origin"):
        abort(400)
    if _rate_limited(registry(), "huawei-app", "", limit=30):
        abort(429)
    body = request.get_json()
    if not isinstance(body, dict) or body.get("flow") not in (None, "quick"):
        abort(400)
    try:
        code = body.get("code")
        if body.get("flow") == "quick":
            identity = huawei.verified_quick_identity(code)
        else:
            identity = huawei.verified_identity(code, "APP")
    except huawei.QuickLoginError as error:
        current_app.logger.warning("Huawei native quick login rejected (%s)", error.code)
        if error.code in (60010013, 60180003, 60180007):
            return jsonify(error="华为一键登录的客户端或权限配置校验失败，可使用华为账号普通登录。"), 401
        if error.code in (60180008, 60180009):
            return jsonify(error="当前华为账号无法使用一键登录，可使用华为账号普通登录。"), 401
        if error.code in (60010012, 60180004, 60180005, 60180006):
            return jsonify(error="华为一键登录授权已失效，请重新授权。"), 401
        return jsonify(error="华为一键登录暂时不可用，可使用华为账号普通登录。"), 401
    except (ValueError, URLError, TimeoutError):
        if body.get("flow") == "quick":
            return jsonify(error="华为一键登录暂时不可用，可使用华为账号普通登录。"), 401
        return jsonify(error="华为账号授权验证失败"), 401
    try:
        account, draft = _huawei_sign_in(identity)
    except ValueError:
        return jsonify(error="华为账号无法登录，请检查账号状态。"), 403
    return jsonify(ticket=issue_handoff(account["_id"] if account else None, huawei_setup=draft))


@bp.get("/auth/huawei/app/complete")
def app_complete():
    ticket = take_handoff(request.cookies.get(HANDOFF_COOKIE))
    if ticket and ticket.get("huawei_setup"):
        start_huawei_setup(ticket["huawei_setup"])
        response = redirect(url_for("auth.account_setup"))
    else:
        account = registry().accounts.find_one({"_id": ticket["account_id"]}) if ticket and ticket.get("account_id") else None
        response = _login_result(account) if account else redirect(url_for("auth.parent_login"))
    response.delete_cookie(HANDOFF_COOKIE, secure=True, httponly=True, samesite="Strict")
    return response


