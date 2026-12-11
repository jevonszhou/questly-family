"""Registration challenges and account settings."""

import re
import secrets
from datetime import timedelta
from urllib.parse import urlencode

from flask import Blueprint, abort, current_app, flash, g, redirect, render_template, request, session, url_for
from pymongo.errors import DuplicateKeyError

from ..db import registry
from ..billing import feature_enabled
from ..huawei import enabled as huawei_enabled
from ..families import needs_account_setup, profile_ready, start_account, token_key
from ..identities import (consume_challenge, delivery_enabled, https_json, phone_account, save_verified_contact,
                          send_challenge, social_account, unlink_social, verified_recently)
from ..models import now
from .auth import _rate_limited, account_destination, account_username, normalize_phone

bp = Blueprint("identities", __name__)


def wechat_enabled():
    return all(current_app.config.get(k) for k in ("PUBLIC_ORIGIN", "WECHAT_WEB_ID", "WECHAT_WEB_SECRET",
                                                  "WECHAT_PLATFORM_NAMESPACE")) and feature_enabled("wechat_login")


def sms_enabled():
    return delivery_enabled("sms") and feature_enabled("sms_login")


def _contact_phone(value):
    value = value.strip()
    digits = normalize_phone(value)
    if not digits or not re.fullmatch(r"[1-9][0-9]{7,14}", digits):
        return None
    if value.startswith("+") or re.fullmatch(r"861[3-9][0-9]{9}", digits):
        return digits
    return None


def _challenge_limits(kind, destination):
    root = registry()
    if (_rate_limited(root, f"{kind}-send-ip", "", limit=10)
            or _rate_limited(root, f"{kind}-send-target", destination, limit=4, global_scope=True)):
        abort(429)


@bp.route("/auth/sms", methods=["GET", "POST"])
def sms():
    if not sms_enabled():
        abort(404)
    if g.account:
        return redirect(account_destination(g.account))
    if request.method == "POST":
        try:
            if request.form.get("action") == "verify":
                challenge_id = session.get("sms_challenge", "")
                if _rate_limited(registry(), "sms-verify", challenge_id, limit=6, global_scope=True):
                    abort(429)
                proof = consume_challenge(challenge_id, request.form.get("code", ""), "sms", "login")
                if not proof:
                    raise ValueError("验证码错误或已过期。")
                account, created = phone_account(proof["destination"])
                if not start_account(account, verified=True):
                    raise ValueError("该账号暂不可用。")
                if created:
                    return redirect(url_for("parent.account"))
                return redirect(account_destination(account))
            phone = _contact_phone(request.form.get("phone", ""))
            if not phone:
                raise ValueError("请输入有效的手机号码。")
            _challenge_limits("sms", phone)
            session["sms_challenge"] = send_challenge("sms", phone, "login")
        except ValueError as error:
            flash(str(error), "error")
        return redirect(url_for("identities.sms"))
    return render_template("auth/sms.html", sent="sms_challenge" in session)


@bp.route("/account/identity", methods=["GET", "POST"])
def profile():
    return redirect(url_for("parent.account"), code=307 if request.method == "POST" else 302)


def may_update_identity():
    return bool(g.account and not needs_account_setup(g.account)
                and (not g.user or g.is_family_parent) and verified_recently())


def update_identity():
    if not may_update_identity():
        flash("请退出后使用原有登录方式重新验证，再修改系统账号资料。", "error")
        return
    try:
        action = request.form.get("action")
        if action == "username":
            username = account_username(request.form.get("username", ""))
            registry().accounts.update_one({"_id": g.account["_id"], "status": {"$ne": "disabled"}},
                                           {"$set": {"username": username}})
            flash("用户名已保存。", "success")
        elif action == "verify-phone":
            challenge_id = session.get("profile_phone", "")
            if _rate_limited(registry(), "profile-phone-verify", challenge_id, limit=6, global_scope=True):
                abort(429)
            proof = consume_challenge(challenge_id, request.form.get("code", ""), "sms", "profile")
            if not proof:
                raise ValueError("验证码错误或已过期。")
            save_verified_contact("phone", proof["destination"])
            flash("手机号已验证。", "success")
        elif action in ("phone", "email"):
            kind = "sms" if action == "phone" else "email"
            if not delivery_enabled(kind):
                abort(503)
            value = request.form.get(action, "").strip().lower()
            if action == "phone":
                value = _contact_phone(value)
                if not value:
                    raise ValueError("请输入有效的手机号码。")
            elif len(value) > 254 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value):
                raise ValueError("请输入有效的邮件地址。")
            _challenge_limits(kind, value)
            challenge_id = send_challenge(kind, value, "profile", lambda challenge, code:
                current_app.config["PUBLIC_ORIGIN"] + url_for("identities.email_verify", challenge=challenge, code=code))
            if kind == "sms":
                session["profile_phone"] = challenge_id
            flash("验证信息已发送。", "success")
        elif action in ("unlink-wechat", "unlink-huawei"):
            fresh = unlink_social(action.removeprefix("unlink-"), g.account["_id"], phone_usable=sms_enabled(),
                                  wechat_usable=wechat_enabled(), huawei_usable=huawei_enabled("WEB") or huawei_enabled("APP"))
            start_account(fresh, verified=True)
            flash("已解除登录方式关联。", "success")
        else:
            abort(400)
    except (ValueError, DuplicateKeyError) as error:
        flash("该账号资料已被使用。" if isinstance(error, DuplicateKeyError) else str(error), "error")


def identity_context():
    linked = set(registry().auth_identities.distinct("provider", {"account_id": g.account["_id"]}))
    if g.account.get("huawei_union_id"):
        linked.add("huawei")
    return dict(linked=linked, sms_available=delivery_enabled("sms"), email_available=delivery_enabled("email"),
                pending_phone="profile_phone" in session, profile_complete=profile_ready(g.account))


@bp.route("/account/verify-email", methods=["GET", "POST"])
def email_verify():
    if not may_update_identity():
        abort(403)
    values = request.form if request.method == "POST" else request.args
    challenge = values.get("challenge", "")
    code = values.get("code", "")
    if request.method == "POST":
        proof = consume_challenge(challenge, code, "email", "profile")
        if not proof:
            flash("验证链接已过期，请在发起验证的浏览器重试。", "error")
        else:
            try:
                save_verified_contact("email", proof["destination"])
                flash("邮箱已验证。", "success")
            except (DuplicateKeyError, ValueError):
                flash("邮箱无法绑定，请使用其他邮箱重试。", "error")
        return redirect(url_for("parent.account"))
    response = current_app.make_response(render_template("auth/verify_email.html", challenge=challenge, code=code))
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def begin_oauth(provider, *, bind, retried=False):
    if bind and not may_update_identity():
        abort(403)
    state = secrets.token_urlsafe(24)
    registry().capabilities.insert_one({"_id": token_key(state), "kind": f"oauth:{provider}",
                                       "account_id": g.account["_id"] if bind else None,
                                       "retried": retried,
                                       "expires_at": now() + timedelta(minutes=5)})
    session[f"oauth:{provider}"] = state
    return state


def finish_oauth(provider):
    state = request.args.get("state", "")
    expected = session.get(f"oauth:{provider}", "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{32}", state) or not secrets.compare_digest(state, expected):
        abort(400)
    claim = registry().capabilities.find_one_and_delete({"_id": token_key(state), "kind": f"oauth:{provider}",
                                                         "expires_at": {"$gt": now()}})
    if not claim or (claim["account_id"] and (not may_update_identity() or claim["account_id"] != g.account["_id"])):
        abort(400)
    session.pop(f"oauth:{provider}", None)
    return claim


@bp.post("/auth/wechat/web")
def wechat_start():
    if not wechat_enabled():
        abort(404)
    state = begin_oauth("wechat", bind=bool(g.account))
    return redirect("https://open.weixin.qq.com/connect/qrconnect?" + urlencode({
        "appid": current_app.config["WECHAT_WEB_ID"], "scope": "snsapi_login", "response_type": "code", "state": state,
        "redirect_uri": current_app.config["PUBLIC_ORIGIN"] + url_for("identities.wechat_callback"),
    }) + "#wechat_redirect")


@bp.get("/auth/wechat/callback")
def wechat_callback():
    if not wechat_enabled():
        abort(404)
    bind_to = finish_oauth("wechat")["account_id"]
    try:
        code = request.args.get("code", "")
        if not 1 <= len(code) <= 4096:
            raise ValueError("Missing authorization")
        appid = current_app.config["WECHAT_WEB_ID"]
        token = https_json("https://api.weixin.qq.com/sns/oauth2/access_token?" + urlencode({
            "appid": appid, "secret": current_app.config["WECHAT_WEB_SECRET"],
            "code": code, "grant_type": "authorization_code",
        }))
        if not isinstance(token, dict) or not token.get("access_token") or not isinstance(token.get("openid"), str) or not token["openid"]:
            raise ValueError("Invalid WeChat identity")
        aliases = [(appid, "openid", token["openid"])]
        if isinstance(token.get("unionid"), str) and token["unionid"]:
            aliases.append((current_app.config["WECHAT_PLATFORM_NAMESPACE"], "unionid", token["unionid"]))
        account = social_account("wechat", aliases, bind_to=bind_to)
        if bind_to:
            flash("微信账号已关联。", "success")
            return redirect(url_for("parent.account"))
        if not start_account(account, verified=True):
            raise ValueError("Account disabled")
        return redirect(account_destination(account))
    except (OSError, ValueError):
        flash("微信授权未完成，请检查绑定状态后重试。", "error")
        return redirect(url_for("parent.account" if bind_to else "auth.parent_login"))
