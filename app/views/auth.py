import hashlib
import hmac
import re
import secrets
from datetime import datetime, timedelta, timezone

from flask import Blueprint, abort, current_app, flash, g, make_response, redirect, render_template, request, session, url_for
from pymongo.errors import DuplicateKeyError
from werkzeug.security import generate_password_hash

from ..db import get_db, registry
from ..families import (end_account, generated_username, needs_account_setup, pin_fields, profile_ready,
                        start_account, start_huawei_setup, take_handoff, valid_pin, visible_members)
from ..identities import (IdentityConflict, activate_email, consume_challenge, create_account, delivery_enabled,
                          finish_huawei_setup, request_password_reset, reset_password, send_activation_link, send_challenge)
from ..i18n import translate
from ..models import check_password, now, oid, valid_parent_username, verify_member_pin

bp = Blueprint("auth", __name__)
HANDOFF_COOKIE = "__Host-questly-handoff"


def _attempt_id(role, identity, *, global_scope=False):
    source = "global" if global_scope else request.remote_addr or "unknown"
    material = f"{role}:{source}:{identity.strip().lower()}"
    return hmac.new(current_app.config["SECRET_KEY"].encode(), material.encode(), hashlib.sha256).hexdigest()


def _rate_limited(db, role, identity, limit=8, *, global_scope=False):
    now = datetime.now(timezone.utc)
    namespace = _attempt_id(role, identity, global_scope=global_scope)
    bucket = int(now.timestamp() // 900)
    row = db.auth_attempts.find_one_and_update(
        {"_id": f"{namespace}:{bucket}"},
        {"$inc": {"attempts": 1}, "$setOnInsert": {"expires_at": now + timedelta(hours=1)}},
        upsert=True, return_document=True,
    )
    return row.get("attempts", 0) > limit


def account_next_action(account):
    if needs_account_setup(account):
        return "setup_account"
    if account.get("onboarding_required") and not profile_ready(account):
        return "complete_profile"
    return "select_member"


def account_destination(account):
    endpoint = {"setup_account": "auth.account_setup", "complete_profile": "parent.account",
                "select_member": "public.who"}[account_next_action(account)]
    return url_for(endpoint)


def normalize_phone(value):
    value = re.sub(r"[ ()-]", "", value)
    if not re.fullmatch(r"\+?[0-9]{7,15}", value):
        return None
    digits = value.lstrip("+")
    if not value.startswith("+") and re.fullmatch(r"1[3-9][0-9]{9}", digits):
        return "86" + digits
    return digits


def account_email(value):
    email = value.strip().lower()
    if not email or len(email) > 254 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
        raise ValueError("请输入有效的邮件地址。")
    return email


def account_username(value):
    username = value.strip().lower()
    if not username or not valid_parent_username(username) or normalize_phone(username) or username in ("admin", "root", "system"):
        raise ValueError("请输入有效且非保留的用户名。")
    return username


def account_contacts(form, *, required=False):
    email = form.get("email", "").strip()
    phone = form.get("phone", "").strip()
    normalized = normalize_phone(phone) if phone else None
    if (phone or required) and not normalized:
        raise ValueError("请输入有效的手机号。国际号码可带国家区号。")
    return {"email": account_email(email) if email or required else None, "phone": normalized}


def new_password(form):
    password = form.get("password", "")
    if not 8 <= len(password) <= 128:
        raise ValueError("密码须为 8 至 128 个字符。")
    if password != form.get("confirm_password", ""):
        raise ValueError("两次输入的登录密码不一致。")
    return password


def password_matches(account):
    password = request.form.get("password", "")
    return 0 < len(password) <= 128 and check_password(account, password)


def password_sign_in(identity, password):
    db = registry()
    identity = identity.strip().lower()[:320]
    phone = normalize_phone(identity)
    if "@" in identity:
        field = "email"
    elif phone:
        field, identity = "phone", phone
    else:
        field = "username"
    if _rate_limited(db, "login", "", limit=30) or _rate_limited(db, "login-user", identity):
        abort(429)
    account = db.accounts.find_one({field: identity})
    return account if 0 < len(password) <= 128 and check_password(account, password) else None


def unlock_member(member, pin, *, setup_password=""):
    db = get_db()
    if _rate_limited(db, "pin", str(member["_id"])):
        abort(429)
    parent = member["role"] == "parent"
    setup = parent and not member.get("pin_hash") and member["_id"] == g.membership["user_id"]
    if setup and valid_pin(pin) and 0 < len(setup_password) <= 128 and check_password(g.account, setup_password):
        member = db.users.find_one_and_update(
            {"_id": member["_id"], "pin_hash": None, "status": {"$ne": "inactive"}},
            {"$set": pin_fields(pin), "$inc": {"auth_version": 1}},
            return_document=True,
        )
        if not member:
            return None
    elif not (valid_pin(pin) and verify_member_pin(member, pin)):
        return None
    fields = {"family_id": g.family_id, "uid": member["_id"], "auth_version": int(member.get("auth_version", 0))}
    if not parent:
        # Rotate the browser draft namespace even when the same child unlocks again.
        fields["draft_scope"] = secrets.token_hex(12)
    update = {"$set": fields}
    if not parent or member["_id"] != g.membership["user_id"]:
        update["$unset"] = {"verified_at": ""}
    result = registry().account_sessions.update_one({"_id": g.account_session["_id"]}, update)
    if result.matched_count:
        session.pop("celebrate", None)
        session.pop("submitted_draft", None)
        return member
    return None


def lock_member():
    if g.family_id:
        registry().account_sessions.update_one(
            {"_id": g.account_session["_id"]},
            {"$unset": {"family_id": "", "uid": "", "auth_version": ""}},
        )
    session.pop("celebrate", None)


@bp.route("/login", methods=["GET", "POST"])
def parent_login():
    if g.account:
        return redirect(account_destination(g.account))
    if g.huawei_setup:
        return redirect(url_for("auth.account_setup"))
    if request.method == "POST":
        account = password_sign_in(request.form.get("identity", ""), request.form.get("password", ""))
        if account:
            if account.get("email_activation_pending") and account.get("status") != "disabled":
                flash("请先打开邮件中的激活链接，或在此重新发送链接。", "error")
                return redirect(url_for("auth.email_activation"))
            if start_account(account, verified=True):
                return redirect(account_destination(account))
        flash("账号或密码错误。", "error")
    return render_template("auth/login.html")


@bp.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if g.account or g.huawei_setup:
        return redirect(url_for("auth.parent_login"))
    available = delivery_enabled("email")
    template = "auth/forgot_password.html"
    if request.method == "GET":
        return render_template(template, email_available=available)
    sending = request.form.get("action") == "send-code"
    json_reply = sending and request.accept_mimetypes.best == "application/json"
    if not available:
        if json_reply:
            return {"message": translate("邮件服务暂不可用，请稍后再试。")}, 503
        return render_template(template, email_available=False), 503
    root = registry()
    try:
        email = account_email(request.form.get("email", ""))
        if sending:
            if (_rate_limited(root, "password-reset-ip", "", limit=10)
                    or _rate_limited(root, "password-reset-email", email, limit=3, global_scope=True)):
                abort(429)
            message = "若邮箱已验证且账号可用，你将收到验证码。请在本页输入，10 分钟内有效。"
            if json_reply:
                response = make_response({"message": translate(message)})
            else:
                flash(message, "success")
                response = make_response(render_template(template, email_available=True))
            request_password_reset(email, response)
            return response
        if _rate_limited(root, "password-reset-verify", "", limit=30):
            abort(429)
        password = new_password(request.form)
        code = request.form.get("code", "").strip()
        if not re.fullmatch(r"[0-9]{6}", code) or not reset_password(email, code, password):
            raise ValueError("验证码无效或已过期，请在获取验证码的浏览器中重试。")
    except ValueError as error:
        if json_reply:
            return {"message": translate(str(error))}, 400
        flash(str(error), "error")
        return render_template(template, email_available=True), 400
    end_account()
    flash("密码已重置，请使用新密码重新登录。", "success")
    return redirect(url_for("auth.parent_login"))


@bp.route("/account/setup", methods=["GET", "POST"])
def account_setup():
    draft = g.huawei_setup
    if not draft:
        if g.account and needs_account_setup(g.account) and g.account.get("huawei_union_id"):
            contacts = g.account_session.get("setup_contacts", {}).copy()
            for kind in ("email", "phone"):
                if g.account.get(kind):
                    contacts.update({kind: g.account[kind], f"{kind}_verified": bool(g.account.get(f"{kind}_verified_at"))})
            start_huawei_setup({"union_id": g.account["huawei_union_id"], "contacts": contacts,
                                "username": g.account.get("username") or generated_username()})
            return redirect(url_for("auth.account_setup"))
        if g.account:
            if not needs_account_setup(g.account):
                return redirect(account_destination(g.account))
            end_account()
        return redirect(url_for("auth.parent_login"))
    contacts = draft["contacts"]
    if request.method == "POST":
        try:
            fields = account_contacts(request.form, required=True)
            password = new_password(request.form)
            for kind, value in tuple(fields.items()):
                if value == contacts.get(kind) and contacts.get(f"{kind}_verified"):
                    fields[f"{kind}_verified_at"] = now()
            fields["password_hash"] = generate_password_hash(password)
            account = finish_huawei_setup(draft, fields)
        except IdentityConflict as error:
            end_account()
            flash(str(error), "error")
            return redirect(url_for("auth.parent_login"))
        except ValueError as error:
            flash(str(error), "error")
        except DuplicateKeyError as error:
            if "username" in (error.details or {}).get("keyPattern", {}):
                draft["username"] = generated_username()
                registry().capabilities.update_one({"_id": draft["_id"], "kind": "huawei-setup"},
                                                   {"$set": {"username": draft["username"]}})
                flash("账号名已重新生成。请再次确认并保存。", "error")
            else:
                flash("该手机号或邮件地址已被使用，请更换后重试。", "error")
        else:
            if not start_account(account, verified=True):
                abort(403)
            return redirect(account_destination(account))
    phone = contacts.get("phone")
    return render_template("auth/account_setup.html", username=draft["username"],
                           phone=f"+{phone}" if phone else "", email=contacts.get("email", ""))


@bp.route("/register", methods=["GET", "POST"])
def register():
    if g.account:
        return redirect(account_destination(g.account))
    if g.huawei_setup:
        return redirect(url_for("auth.account_setup"))
    email_available = delivery_enabled("email") and bool(current_app.config["PUBLIC_ORIGIN"])
    if request.method == "POST" and email_available:
        if request.form.get("action") == "send-code":
            return _registration_code()
        root = registry()
        if _rate_limited(root, "account-register-ip", "", limit=10):
            abort(429)
        try:
            email = account_email(request.form.get("email", ""))
            password = new_password(request.form)
            code = request.form.get("code", "").strip()
            challenge_id = session.get("registration_challenge", "")
            if not challenge_id or not re.fullmatch(r"[0-9]{6}", code):
                raise ValueError("请获取并输入 6 位邮箱验证码。")
            if _rate_limited(root, "registration-code-verify", challenge_id, limit=6, global_scope=True):
                abort(429)
            fields = {"email": email, "password_hash": generate_password_hash(password),
                      "email_activation_pending": True, "onboarding_required": False}

            def register_verified(transaction):
                if not consume_challenge(challenge_id, code, "email", "registration",
                                         destination=email, transaction=transaction):
                    raise ValueError("邮箱验证码不正确、已过期，或与当前邮箱不匹配。")
                return create_account(root, fields, transaction)

            with root.client.start_session() as handle:
                account = handle.with_transaction(register_verified)
        except DuplicateKeyError:
            flash("该邮箱已被使用，或账号生成遇到冲突。请登录已有账号，或重试注册。", "error")
        except ValueError as error:
            flash(str(error), "error")
        else:
            session.pop("registration_challenge", None)
            try:
                send_activation_link(account, _activation_url)
                flash("注册成功。请打开邮件中的激活链接，激活后即可登录。", "success")
            except ValueError as error:
                flash(str(error), "error")
            return redirect(url_for("auth.email_activation"))
    status = 503 if request.method == "POST" and not email_available else 200
    return render_template("auth/register.html", email_available=email_available), status


def _registration_code():
    status = 200
    try:
        root = registry()
        email = account_email(request.form.get("email", ""))
        if (_rate_limited(root, "registration-code-ip", "", limit=10)
                or _rate_limited(root, "registration-code-address", email, limit=3, global_scope=True)):
            abort(429)
        policy = root.feature_policies.find_one({"_id": "registration"})
        if policy and not policy.get("enabled", True):
            raise ValueError("系统暂未开放新账号注册。")
        if not root.accounts.find_one({"email": email}, {"_id": 1}):
            session["registration_challenge"] = send_challenge("email", email, "registration")
        message = "若此邮箱尚未注册，验证码将发送到该邮箱，10 分钟内有效。"
    except ValueError as error:
        message, status = str(error), 400
    if request.accept_mimetypes.best == "application/json":
        return {"message": translate(message)}, status
    flash(message, "success" if status == 200 else "error")
    return render_template("auth/register.html", email_available=True), status


def _activation_url(account_id, token):
    return current_app.config["PUBLIC_ORIGIN"] + url_for("auth.email_activation", account=str(account_id), token=token)


@bp.route("/account/activate", methods=["GET", "POST"])
def email_activation():
    if g.account:
        return redirect(account_destination(g.account))
    if g.huawei_setup:
        return redirect(url_for("auth.account_setup"))
    email_available = delivery_enabled("email") and bool(current_app.config["PUBLIC_ORIGIN"])
    link_account = request.values.get("account", "")
    link_token = request.values.get("token", "")
    if request.method == "POST":
        root = registry()
        try:
            action = request.form.get("action")
            if action == "confirm-link":
                if _rate_limited(root, "activation-link-ip", "", limit=25):
                    abort(429)
                if (not re.fullmatch(r"[a-f0-9]{24}", link_account)
                        or not re.fullmatch(r"[A-Za-z0-9_-]{43}", link_token)
                        or not activate_email({"_id": oid(link_account)}, link_token, "activation-link")):
                    raise ValueError("激活链接无效、已过期或已使用。请重新发送激活链接。")
                flash("账号已激活，请登录。", "success")
                return redirect(url_for("auth.parent_login"))
            email = account_email(request.form.get("email", ""))
            if action == "resend":
                if not email_available:
                    raise ValueError("激活邮件发送暂不可用。")
                if (_rate_limited(root, "activation-send-ip", "", limit=10)
                        or _rate_limited(root, "activation-send-address", email, limit=3, global_scope=True)):
                    abort(429)
                account = root.accounts.find_one({"email": email, "email_activation_pending": True,
                                                   "status": {"$ne": "disabled"}})
                if account:
                    send_activation_link(account, _activation_url)
                flash("若此邮箱有待激活账号，新的激活链接将发送至该邮箱。", "success")
            else:
                if (_rate_limited(root, "activation-verify-ip", "", limit=25)
                        or _rate_limited(root, "activation-verify-address", email, limit=6, global_scope=True)):
                    abort(429)
                code = request.form.get("code", "").strip()
                if not re.fullmatch(r"[0-9]{6}", code) or not activate_email({"email": email}, code, "activation"):
                    raise ValueError("邮箱或验证码不正确，或者验证码已失效。")
                flash("账号已激活，请登录。", "success")
                return redirect(url_for("auth.parent_login"))
        except ValueError as error:
            flash(str(error), "error")
    response = current_app.make_response(render_template(
        "auth/activate.html", email_available=email_available,
        link_account=link_account if request.method == "GET" else "",
        link_token=link_token if request.method == "GET" else "",
    ))
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@bp.route("/hi/<user_id>", methods=["GET", "POST"])
def member_login(user_id):
    if not g.family_id:
        return redirect(url_for("public.who"))
    db = get_db()
    member = db.users.find_one(visible_members({"_id": oid(user_id)}))
    if not member:
        abort(404)
    parent = member["role"] == "parent"
    setup = parent and not member.get("pin_hash") and member["_id"] == g.membership["user_id"]
    if request.method == "POST":
        if unlock_member(member, request.form.get("pin", "").strip(),
                         setup_password=request.form.get("password", "")):
            return redirect(url_for("parent.dashboard" if parent else "kid.home"))
        flash("请输入正确的账号密码和 4 至 6 位数字 PIN。" if setup else "PIN 不正确，请重试。", "error")
        return redirect(url_for("auth.member_login", user_id=user_id))
    return render_template("auth/member_pin.html", member=member, setup=setup)


@bp.post("/switch")
def switch_identity():
    lock_member()
    return redirect(url_for("public.who"))


@bp.post("/logout")
def logout():
    from .biometric import revoke_on_logout
    revoke_on_logout()
    take_handoff(request.cookies.get(HANDOFF_COOKIE))
    end_account()
    response = redirect(url_for("auth.parent_login"))
    response.delete_cookie(HANDOFF_COOKIE, secure=True, httponly=True, samesite="Strict")
    return response


@bp.get("/account/relogin")
def logout_prompt():
    return render_template("auth/relogin.html")
