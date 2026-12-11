"""Platform operations with independent password and TOTP authentication."""

import base64
import hashlib
import hmac
import re
import secrets
import time
from datetime import datetime, timedelta
from functools import wraps
from zoneinfo import ZoneInfo

from flask import Blueprint, abort, current_app, flash, g, redirect, render_template, request, session, url_for
from pymongo.errors import DuplicateKeyError
from werkzeug.security import check_password_hash

from .. import billing
from ..db import family_db, registry
from ..families import OPEN_FAMILY, token_key
from ..models import now, oid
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
    return render_template("ops/login.html")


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


@bp.get("")
@require_ops()
def home():
    root = registry()
    role = g.ops["role"]
    search = request.args.get("q", "").strip().lower()[:254]
    query = {("email" if "@" in search else "username"): search} if search else {}
    overview, membership_ends = _overview(root)
    families = list(root.families.aggregate([{"$sort": {"created_at": -1}}, {"$limit": 50},
        {"$lookup": {"from": "memberships", "localField": "_id", "foreignField": "family_id", "as": "members"}}]))
    family_labels = {}
    shown_memberships = sorted(membership_ends.items(), key=lambda item: item[1])[:50] if role in ("admin", "billing") else []
    for family_id in {row["_id"] for row in families} | {family_id for family_id, _ in shown_memberships}:
        settings = family_db(family_id).family_settings.find_one({"_id": "family"}, {"family_name": 1})
        family_labels[family_id] = (settings or {}).get("family_name") or str(family_id)
    return render_template("ops/home.html", role=role, features=FEATURES,
        overview=overview, membership_rows=shown_memberships, membership_ends=membership_ends,
        family_labels=family_labels, families=families,
        flags={row["_id"]: row.get("enabled", True) for row in root.feature_policies.find({})},
        analysis_access=(root.feature_policies.find_one({"_id": "family_analysis"}) or {}).get("access", "membership"),
        users=root.accounts.find(query, {"username": 1, "email": 1, "phone": 1, "status": 1,
                                         "email_activation_pending": 1}).limit(50)
            if role in ("admin", "support") else [],
        prices=root.membership_prices.find({}).sort("effective_at", -1).limit(30) if role in ("admin", "billing") else [],
        refunds=root.refunds.find({}).sort("created_at", -1).limit(30) if role in ("admin", "billing") else [],
        payment_review=root.payment_review.find({}).sort("updated_at", -1).limit(30)
            if role in ("admin", "billing") else [],
        audit_logs=root.ops_audit_logs.find({}).sort("created_at", -1).limit(30) if role == "admin" else [],
        amount=billing.amount_text, mask=_mask)


def _reason():
    reason = request.form.get("reason", "").strip()
    if not 1 <= len(reason) <= 200:
        abort(400)
    return reason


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
    registry().feature_policies.update_one({"_id": name}, {"$set": fields}, upsert=True)
    audit(f"feature:{state}", name, reason)
    return redirect(url_for("ops.home"))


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
        return redirect(url_for("ops.home"))
    if action != "sessions":
        update["$set"] = {"status": "disabled" if action == "disable" else "active"}
    if not root.accounts.update_one({"_id": target}, update).matched_count:
        abort(404)
    audit(f"account:{action}", target, reason)
    return redirect(url_for("ops.home"))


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
        flash("此家庭已由最后一位家长解绑并归档，保留为历史记录。", "error")
        return redirect(url_for("ops.home"))
    if not root.families.update_one({"_id": target, "archived_by_account_id": {"$exists": bool(family.get("archived_by_account_id"))}},
                                    {"$set": {"status": state}}).matched_count:
        abort(409)
    if state != "active":
        root.account_sessions.update_many({"family_id": target}, {"$unset": {"family_id": "", "uid": "", "auth_version": ""}})
        root.family_invitations.update_many({"family_id": target, "status": "open"}, {"$set": {"status": "revoked"}})
    audit(f"family:{state}", target, reason)
    return redirect(url_for("ops.home"))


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
    return redirect(url_for("ops.home"))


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
    return redirect(url_for("ops.home"))


@bp.post("/prices")
@require_ops("admin", "billing")
def price_create():
    reason = _reason()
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
    return redirect(url_for("ops.home"))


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
    if not order:
        abort(409)

    def approve(transaction):
        requested = root.refunds.update_one({"_id": refund_id, "status": "requested"},
                                            {"$set": {"status": "processing", "updated_at": now()}},
                                            session=transaction)
        audit("refund:submit", refund_id, reason, transaction=transaction)
        return bool(requested.modified_count)

    with root.client.start_session() as handle:
        first_submission = handle.with_transaction(approve)
    try:
        if first_submission:
            billing.record_refund(order, refund, billing.gateway().request_refund(order, refund))
        else:
            billing.sync_refund(order, refund)
    except (OSError, ValueError, KeyError):
        flash("退款结果待确认，请通过原退款单查询或稍后重试。", "error")
    return redirect(url_for("ops.home"))
