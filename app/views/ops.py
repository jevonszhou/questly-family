"""Platform operations with independent password and TOTP authentication."""

import base64
import hashlib
import hmac
import io
import re
import secrets
import time
from datetime import datetime, timedelta
from functools import wraps
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile
from zoneinfo import ZoneInfo

from flask import Blueprint, abort, current_app, flash, g, redirect, render_template, request, send_file, session, url_for
from pymongo.errors import DuplicateKeyError
from werkzeug.security import check_password_hash

from .. import billing, huawei
from ..db import family_db, registry
from ..families import MAX_INVITE_HOURS, OPEN_FAMILY, invitation_hours, token_key
from ..identities import delivery_enabled
from ..models import now, oid
from ..version import VERSION_LABEL, __version__
from .identities import wechat_configured
from .partial import MAIN_SCHEMA, PARTIAL_HEADER
from .auth import _rate_limited, account_username, normalize_phone

bp = Blueprint("ops", __name__, url_prefix="/ops")


def _totp_step(secret, supplied):
    if not re.fullmatch(r"[0-9]{6}", supplied):
        return None
    try:
        secret = secret.strip().upper()
        key = base64.b32decode(secret + "=" * (-len(secret) % 8))
        if len(key) < 16:
            return None
    except ValueError:
        return None
    counter = int(time.time()) // 30
    for step in (counter, counter - 1, counter + 1):
        digest = hmac.new(key, step.to_bytes(8, "big"), hashlib.sha1).digest()
        offset = digest[-1] & 15
        number = (int.from_bytes(digest[offset:offset + 4], "big") & 0x7fffffff) % 1000000
        if hmac.compare_digest(f"{number:06d}", supplied):
            return step
    return None


def _configuration():
    config = current_app.config
    password_hash, totp = config["OPS_PASSWORD_HASH"], config["OPS_TOTP_SECRET"]
    role = config["OPS_ROLE"]
    if not password_hash or not totp or role not in ("admin", "support", "billing"):
        abort(404)
    return password_hash, totp, role


def require_ops(*roles):
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            _, _, role = _configuration()
            grant = session.get("ops_grant")
            if not grant:
                return redirect(url_for("ops.login"))
            row = registry().capabilities.find_one({"_id": token_key(grant), "kind": "ops", "role": role,
                                                    "expires_at": {"$gt": now()}})
            if not row:
                session.pop("ops_grant", None)
                return redirect(url_for("ops.login"))
            if roles and role not in roles:
                abort(403)
            g.ops = row
            return view(*args, **kwargs)
        return wrapped
    return decorator


def audit(action, target, reason, *, transaction=None):
    registry().ops_audit_logs.insert_one({"actor": g.ops["actor"], "role": g.ops["role"], "action": action,
                                         "target": str(target), "reason": reason, "created_at": now()},
                                        session=transaction)


@bp.route("/login", methods=["GET", "POST"])
def login():
    password_hash, totp, role = _configuration()
    if request.method == "POST":
        root = registry()
        if (_rate_limited(root, "ops-login", "", limit=6)
                or _rate_limited(root, "ops-login-total", "", limit=20, global_scope=True)):
            abort(429)
        password = request.form.get("password", "")
        step = _totp_step(totp, request.form.get("code", ""))
        if step is not None and 1 <= len(password) <= 256 and check_password_hash(password_hash, password):
            try:
                root.ops_security.update_one({"_id": "operator", "totp_step": {"$lt": step}},
                                             {"$set": {"totp_step": step}}, upsert=True)
            except DuplicateKeyError:
                abort(403)
            old = session.pop("ops_grant", None)
            if old:
                root.capabilities.delete_one({"_id": token_key(old), "kind": "ops"})
            grant = secrets.token_urlsafe(32)
            root.capabilities.insert_one({"_id": token_key(grant), "kind": "ops", "role": role,
                                          "actor": current_app.config["OPS_OPERATOR_NAME"],
                                          "expires_at": now() + timedelta(minutes=30)})
            session["ops_grant"] = grant
            return redirect(url_for("ops.home"))
        flash("管理员认证失败。", "error")
    return render_template("ops/login.html", preview_ui=True, ops_ui=True)


@bp.post("/logout")
@require_ops()
def logout():
    registry().capabilities.delete_one({"_id": g.ops["_id"], "kind": "ops"})
    session.pop("ops_grant", None)
    return redirect(url_for("ops.login"))


FEATURES = {"registration": "新用户注册", "new_orders": "会员新购", "family_analysis": "家庭数据分析",
            "sms_login": "短信登录", "wechat_login": "微信登录", "family_invites": "家庭邀请"}


def _mask(value):
    if not value:
        return "—"
    return value[:2] + "••••" + value[-2:]


def _overview(root):
    cutoff = now() - timedelta(days=7)
    recent_logins = root.account_sessions.distinct("account_id", {"verified_at": {"$gte": cutoff}})
    activity = root.accounts.count_documents({
        "status": {"$ne": "disabled"}, "email_activation_pending": {"$ne": True},
        "$or": [{"last_active_at": {"$gte": cutoff}}, {"_id": {"$in": recent_logins}}],
    })
    active_families = root.families.distinct("_id", OPEN_FAMILY)
    memberships = billing.entitlement_ends(root, active_families)
    return {
        "accounts": root.accounts.count_documents({}),
        "families": root.families.count_documents({}),
        "active_families": len(active_families),
        "active_users": activity,
        "members": len(memberships),
        "pending": root.accounts.count_documents({"email_activation_pending": True, "status": {"$ne": "disabled"}}),
        "recent": root.accounts.count_documents({"created_at": {"$gte": cutoff}}),
    }, memberships


# The same allowlist controls the menu and direct page requests.
SECTIONS = {
    "overview": ("运营概览", "home", ("admin", "support", "billing")),
    "accounts": ("注册账号", "user", ("admin", "support")),
    "families": ("家庭清单", "family", ("admin", "support", "billing")),
    "invitations": ("家庭邀请", "swap", ("admin", "support")),
    "membership": ("会员管理", "wallet", ("admin", "billing")),
    "refunds": ("退款与对账", "tasks", ("admin", "billing")),
    "audit": ("近期操作", "history", ("admin",)),
    "releases": ("版本与更新日志", "download", ("admin",)),
    "configuration": ("功能配置", "settings", ("admin",)),
    "development": ("开发与自托管", "download", ("admin",)),
}
INVITE_STATES = {"open": "待使用", "used": "已使用", "expired": "已过期", "revoked": "已撤销"}


def _channels(flags):
    email = delivery_enabled("email") and bool(current_app.config["PUBLIC_ORIGIN"])
    channels = [
        ("注册邮件", email, "registration"),
        ("短信登录", delivery_enabled("sms"), "sms_login"),
        ("华为账号 · 网页", huawei.enabled("WEB"), None),
        ("华为账号 · 鸿蒙", huawei.enabled("APP"), None),
        ("华为一键登录 · 鸿蒙", huawei.enabled("APP"), "quick_permission"),
        ("微信登录 · 网页", wechat_configured(), "wechat_login"),
        ("微信支付 · 网页新购", billing.gateway().enabled(), "new_orders"),
    ]
    for label, ready, feature in channels:
        if feature == "quick_permission":
            state = "需真机验证权限" if ready else "未就绪"
        elif feature and not flags[feature]:
            state = "已暂停"
        elif not ready:
            state = "未就绪"
        elif feature == "new_orders" and not billing.effective_prices():
            state = "无在售方案"
        else:
            state = "已启用"
        yield label, bool(ready), state


def _invitations(root):
    family = request.args.get("family", "").strip()
    state = request.args.get("state", "")
    if (family and not oid(family)) or (state and state not in INVITE_STATES):
        abort(400)
    at = now()
    query = {"family_id": oid(family)} if family else {}
    if state in ("open", "expired"):
        query.update(status="open", expires_at={"$gt" if state == "open" else "$lte": at})
    elif state:
        query["status"] = state
    rows = list(root.family_invitations.find(query, {
        "_id": 0, "family_id": 1, "issued_at": 1, "expires_at": 1,
        "parent_id": 1, "status": 1, "used_at": 1,
    }).sort("issued_at", -1).limit(50))
    for row in rows:
        if row["status"] == "open" and row["expires_at"] <= at:
            row["status"] = "expired"
    return rows


@bp.route("", methods=["GET", "POST"])
@require_ops()
def home():
    root = registry()
    role = g.ops["role"]
    search = request.args.get("q", "").strip().lower()[:254]
    section = request.args.get("section", "accounts" if search else "overview")
    items = [{"key": key, "text": title, "icon": icon,
              "url": url_for("ops.home", section=key) if key != "overview" else url_for("ops.home")}
             for key, (title, icon, roles) in SECTIONS.items() if role in roles]
    if section not in {item["key"] for item in items}:
        abort(403)
    # Operations use the pricing timezone, independent of any signed-in family.
    g.timezone = ZoneInfo(current_app.config["TIMEZONE"])
    day = now().astimezone(g.timezone)
    data = dict(role=role, section=section, menu=items, preview_ui=True, ops_ui=True,
                heading=SECTIONS[section][0], amount=billing.amount_text, mask=_mask,
                day=day)
    ids = set()
    if request.method == "POST" and section != "releases":
        abort(405)
    if section == "releases":
        from .releases import workspace
        data.update(workspace(root))
    if section in ("overview", "families"):
        limit = 5 if section == "overview" else 50
        match = {}
        if section == "families" and search:
            match["_id"] = oid(search)
        families = list(root.families.aggregate([
            {"$match": match}, {"$sort": {"created_at": -1}}, {"$limit": limit},
            {"$lookup": {"from": "memberships", "localField": "_id", "foreignField": "family_id", "as": "members"}},
        ]))
        ids = {row["_id"] for row in families}
        data["families"] = families
        if section == "overview":
            data["overview"], data["membership_ends"] = _overview(root)
        else:
            data["membership_ends"] = billing.entitlement_ends(root, [f["_id"] for f in families
                if f.get("status") not in ("archived", "frozen")])
    if section == "accounts":
        query = {("email" if "@" in search else "username"): search} if search else {}
        data["users"] = root.accounts.find(query, {"username": 1, "email": 1, "phone": 1, "status": 1,
            "email_activation_pending": 1, "created_at": 1}).sort("created_at", -1).limit(50)
    if section == "invitations":
        rows = _invitations(root)
        data.update(invites=rows, invite_states=INVITE_STATES)
        ids = {row["family_id"] for row in rows}
    if section == "membership":
        ends = billing.entitlement_ends(root, root.families.distinct("_id", OPEN_FAMILY))
        rows = sorted(ends.items(), key=lambda item: item[1])[:50]
        data.update(membership_rows=rows, prices=billing.price_history())
        ids = {family_id for family_id, _ in rows}
    if section == "refunds":
        reference = request.args.get("q", "").strip()
        data.update(refunds=root.refunds.find({"order_id": reference} if reference else {}).sort("created_at", -1).limit(30),
                    payment_review=root.payment_review.find({"reference": reference} if reference else {}).sort("updated_at", -1).limit(30))
    if section in ("overview", "audit") and role == "admin":
        data["audit_logs"] = root.ops_audit_logs.find({}).sort("created_at", -1).limit(5 if section == "overview" else 30)
    if section == "development":
        data["version"] = VERSION_LABEL
    if section == "configuration":
        policies = {row["_id"]: row for row in root.feature_policies.find({"_id": {"$in": list(FEATURES)}})}
        flags = {name: policies.get(name, {}).get("enabled", True) for name in FEATURES}
        data.update(features=FEATURES, flags=flags, channels=_channels(flags),
                    analysis_access=policies.get("family_analysis", {}).get("access", "membership"),
                    hours=invitation_hours(policies.get("family_invites")), max_hours=MAX_INVITE_HOURS)
    labels = {}
    for family_id in ids:
        settings = family_db(family_id).family_settings.find_one({"_id": "family"}, {"family_name": 1})
        labels[family_id] = (settings or {}).get("family_name") or "未命名家庭"
    # Only same-section filters may update in place. A different grant or
    # permission level must never reuse this document.
    filters = section in {"accounts", "families", "invitations", "refunds"}
    partial = filters and request.headers.get(PARTIAL_HEADER) == MAIN_SCHEMA
    identity = f"ops:{g.ops['_id']}:{role}:{section}"
    scope = hmac.digest(current_app.secret_key.encode(), identity.encode(), "sha256").hex()
    html = render_template("ops/home.html", family_labels=labels, **data, partial=partial,
                           pilot_scope=scope if filters else "", pilot_schema=MAIN_SCHEMA)
    response = current_app.response_class(html, mimetype="application/json" if partial else "text/html")
    response.vary.add(PARTIAL_HEADER)
    return response


def _back(section):
    if request.form.get("section") == section:
        return redirect(url_for("ops.home", section=section))
    return redirect(url_for("ops.home"))


def _reason():
    reason = request.form.get("reason", "").strip()
    if not 1 <= len(reason) <= 200:
        abort(400)
    return reason


@bp.get("/development/api-spec")
@require_ops("admin")
def api_spec():
    response = send_file(Path(current_app.root_path) / "api-v1.zh-CN.md",
                         mimetype="text/markdown", as_attachment=True, download_name="Questly-API-v1.md")
    response.cache_control.no_store = True
    return response


@bp.get("/development/release.zip")
@require_ops("admin")
def self_hosted_release():
    root = Path(current_app.root_path).parent
    package = io.BytesIO()
    runtime_files = (
        ".dockerignore", ".env.example", "Dockerfile", "docker-compose.yml", "requirements.txt",
        "wsgi.py", "LICENSE", "scripts/init-replica-set.js", "app/api-v1.zh-CN.md",
        "docs/archive/web-release-notes-before-beta.md", "docs/release-center-acceptance.zh-CN.md",
        "docs/api/v1/README.md", "docs/api/v1/openapi.json", "docs/api/v1/requests.http",
        "docs/api/v1/errors.zh-CN.md", "scripts/mock_api_v1.py", "requirements-contract.txt",
        "app/templates/billing/self_hosting_readme.md",
    )
    with ZipFile(package, "w", ZIP_DEFLATED) as archive:
        for name in runtime_files:
            archive.write(root / name, name)
        for directory, suffixes in (
            ("app", {".py"}), ("app/templates", {".html"}),
            ("app/static", {".css", ".js", ".png", ".svg", ".webmanifest", ".webp"}),
        ):
            for path in (root / directory).rglob("*"):
                if path.suffix in suffixes and path.is_file() and not path.is_symlink():
                    if path.resolve().is_relative_to((root / directory).resolve()):
                        archive.write(path, path.relative_to(root).as_posix())
        archive.writestr("README.md", render_template("billing/self_hosting_readme.md", version=VERSION_LABEL))
    package.seek(0)
    response = send_file(package, mimetype="application/zip", as_attachment=True,
                         download_name=f"questly-web-{__version__}.zip")
    response.cache_control.no_store = True
    return response


@bp.post("/configuration")
@require_ops("admin")
def configuration():
    reason = _reason()
    name = request.form.get("feature")
    state = request.form.get("enabled")
    if name not in FEATURES or state not in ("yes", "no"):
        abort(400)
    fields = {"enabled": state == "yes"}
    if name == "family_analysis" and request.form.get("access"):
        access = request.form["access"]
        if access not in ("membership", "free"):
            abort(400)
        fields["access"] = access
    if "hours" in request.form:
        hours = request.form["hours"]
        if name != "family_invites" or not re.fullmatch(r"[0-9]{1,3}", hours) or not 1 <= int(hours) <= MAX_INVITE_HOURS:
            abort(400)
        fields["hours"] = int(hours)
    root = registry()

    def apply_policy(transaction):
        root.feature_policies.update_one({"_id": name}, {"$set": fields}, upsert=True, session=transaction)
        action = f"feature:{state}"
        if "hours" in fields:
            action += f":{fields['hours']}h"
        audit(action, name, reason, transaction=transaction)

    with root.client.start_session() as handle:
        handle.with_transaction(apply_policy)
    flash("功能配置已保存。", "success")
    return _back("configuration")


@bp.post("/accounts/<account_id>")
@require_ops("admin", "support")
def account_update(account_id):
    reason = _reason()
    action = request.form.get("action")
    if action not in ("disable", "restore", "sessions", "profile"):
        abort(400)
    root = registry()
    target = oid(account_id)
    update = {"$inc": {"auth_version": 1}}
    if action == "profile":
        if g.ops["role"] != "admin":
            abort(403)
        try:
            fields = {"username": account_username(request.form.get("username", ""))}
            phone = request.form.get("phone", "").strip()
            if phone:
                fields["phone"] = normalize_phone(phone) if len(phone) <= 40 else None
                if not fields["phone"]:
                    raise ValueError("请输入有效的手机号。")

            def save_profile(transaction):
                account = root.accounts.find_one({"_id": target}, session=transaction)
                if not account:
                    abort(404)
                changes = {name: value for name, value in fields.items() if account.get(name) != value}
                if changes:
                    profile_update = {"$inc": {"auth_version": 1}, "$set": changes}
                    if "phone" in changes:
                        profile_update["$unset"] = {"phone_verified_at": "", "pending_phone": ""}
                    root.accounts.update_one({"_id": target}, profile_update, session=transaction)
                    audit("account:profile", target, reason, transaction=transaction)

            with root.client.start_session() as handle:
                handle.with_transaction(save_profile)
        except (ValueError, DuplicateKeyError) as error:
            flash("用户名或手机号已被使用。" if isinstance(error, DuplicateKeyError) else str(error), "error")
        else:
            flash("账号资料已保存。", "success")
        return _back("accounts")
    if action != "sessions":
        update["$set"] = {"status": "disabled" if action == "disable" else "active"}
    if not root.accounts.update_one({"_id": target}, update).matched_count:
        abort(404)
    audit(f"account:{action}", target, reason)
    return _back("accounts")


@bp.post("/families/<family_id>")
@require_ops("admin", "support")
def family_update(family_id):
    reason = _reason()
    target = oid(family_id)
    state = request.form.get("status")
    if state not in ("active", "frozen", "archived"):
        abort(400)
    root = registry()
    family = root.families.find_one({"_id": target})
    if not family:
        abort(404)
    if state == "active" and family.get("archived_by_account_id"):
        flash("请由最后归档的家长在选择身份页验证账号密码和原家长 PIN 后恢复家庭。", "error")
        return _back("families")
    if not root.families.update_one({"_id": target, "archived_by_account_id": {"$exists": bool(family.get("archived_by_account_id"))}},
                                    {"$set": {"status": state}}).matched_count:
        abort(409)
    if state != "active":
        root.account_sessions.update_many({"family_id": target}, {"$unset": {"family_id": "", "uid": "", "auth_version": ""}})
        root.family_invitations.update_many({"family_id": target, "status": "open"}, {"$set": {"status": "revoked"}})
    audit(f"family:{state}", target, reason)
    return _back("families")


@bp.post("/families/<family_id>/analysis")
@require_ops("admin")
def family_analysis(family_id):
    reason = _reason()
    mode = request.form.get("access")
    if mode not in ("default", "free", "disabled"):
        abort(400)
    target = oid(family_id)
    if not registry().families.update_one({"_id": target}, {"$set": {"analysis_policy": mode}}).matched_count:
        abort(404)
    audit(f"analysis:{mode}", target, reason)
    return _back("families")


@bp.post("/entitlements/<family_id>")
@require_ops("admin", "billing")
def grant(family_id):
    reason = _reason()
    root = registry()
    target = oid(family_id)
    if not root.families.find_one({"_id": target}):
        abort(404)
    action = request.form.get("action")
    if action == "grant":
        try:
            days = int(request.form.get("days", ""))
        except ValueError:
            abort(400)
        if not 1 <= days <= 3660:
            abort(400)
        root.family_entitlements.insert_one({"family_id": target, "source": "operator", "created_at": now(),
                                             "expires_at": now() + timedelta(days=days)})
    elif action == "revoke":
        root.family_entitlements.update_many({"family_id": target, "source": "operator", "revoked_at": {"$exists": False}},
                                              {"$set": {"revoked_at": now()}})
    else:
        abort(400)
    audit(f"entitlement:{action}", target, reason)
    return _back("families")


@bp.post("/prices")
@require_ops("admin", "billing")
def price_create():
    reason = _reason()
    if request.form.get("active") not in ("yes", "no"):
        abort(400)
    plan = request.form.get("plan", "").strip().lower()
    name = request.form.get("name", "").strip()
    try:
        days, amount = int(request.form.get("days", "")), int(request.form.get("amount", ""))
        when = request.form.get("effective_at", "")
        effective_at = datetime.fromisoformat(when).replace(tzinfo=ZoneInfo(current_app.config["TIMEZONE"])) if when else now()
    except ValueError:
        abort(400)
    if not re.fullmatch(r"[a-z0-9_-]{1,24}", plan) or not 1 <= len(name) <= 40 or not 1 <= days <= 3660 or not 1 <= amount <= 1000000:
        abort(400)
    result = registry().membership_prices.insert_one({"plan": plan, "name": name, "days": days,
        "amount": amount, "currency": "CNY", "online": True, "active": request.form.get("active") == "yes",
        "created_at": now(), "effective_at": effective_at})
    audit("price:version", result.inserted_id, reason)
    return _back("membership")


@bp.post("/refunds/<refund_id>")
@require_ops("admin", "billing")
def refund_process(refund_id):
    reason = _reason()
    root = registry()
    refund = root.refunds.find_one({"_id": refund_id})
    if not refund or refund["status"] not in ("requested", "processing"):
        abort(404)
    if not billing.gateway().enabled():
        abort(503)
    order = root.payment_orders.find_one({"_id": refund["order_id"], "status": "paid"})
    if (not order or order.get("refunded_at") or order["amount"] != refund["amount"]
            or order["currency"] != refund["currency"]):
        abort(409)

    def approve(transaction):
        requested = root.refunds.update_one({"_id": refund_id, "status": "requested"},
                                            {"$set": {"status": "processing", "updated_at": now()}},
                                            session=transaction)
        audit("refund:submit" if requested.modified_count else "refund:reconcile", refund_id, reason, transaction=transaction)
        return bool(requested.modified_count)

    with root.client.start_session() as handle:
        first_submission = handle.with_transaction(approve)
    try:
        if first_submission:
            billing.record_refund(order, refund, billing.gateway().request_refund(order, refund))
        else:
            billing.sync_refund(order, refund)
    except (OSError, ValueError, KeyError):
        billing.review_transaction("refund", refund_id, "退款请求结果待确认，请核对原退款单。")
        flash("退款结果待确认，请通过原退款单查询或稍后重试。", "error")
    return _back("refunds")


@bp.post("/review/<kind>/<reference>")
@require_ops("admin", "billing")
def payment_recheck(kind, reference):
    reason = _reason()
    root = registry()
    issue = root.payment_review.find_one({"kind": kind, "reference": reference})
    if kind not in ("order", "refund") or not issue:
        abort(404)
    if not billing.gateway().enabled():
        abort(503)
    audit("recheck:" + kind, reference, reason)
    try:
        if kind == "refund":
            refund = root.refunds.find_one({"_id": reference})
            order = root.payment_orders.find_one({"_id": refund["order_id"]}) if refund else None
            if not order or billing.sync_refund(order, refund, retry_missing=False) != "succeeded":
                raise ValueError("Refund not resolved")
        else:
            order = root.payment_orders.find_one({"_id": reference})
            if not order or order["status"] == "closed":
                raise ValueError("Order requires manual investigation")
            billing.sync_order(order)
            if root.payment_orders.find_one({"_id": reference, "status": "pending"}):
                raise ValueError("Order not resolved")
            root.payment_review.delete_one({"_id": issue["_id"], "updated_at": issue["updated_at"]})
        flash("已根据渠道结果更新交易。", "success")
    except (OSError, ValueError, KeyError):
        flash("交易尚未确认，请保留记录并核对渠道账单。", "error")
    return _back("refunds")
