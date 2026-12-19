"""Account sessions and access to isolated family databases."""

import hashlib
import secrets
from datetime import timedelta

from bson import ObjectId
from flask import current_app, g, request, session
from pymongo.errors import DuplicateKeyError
from werkzeug.security import check_password_hash, generate_password_hash

from .db import ensure_indexes, family_db, registry
from .models import check_password, now, verify_member_pin

LIVE_MEMBERSHIP = {"status": {"$ne": "left"}}
OPEN_FAMILY = {"status": {"$nin": ["archived", "frozen"]}}


def prepare_registry(db):
    for field in ("huawei_union_id", "username", "email", "phone"):
        db.accounts.create_index(field, unique=True,
                                 partialFilterExpression={field: {"$type": "string"}})
    db.memberships.create_index([("account_id", 1), ("family_id", 1)], unique=True)
    db.memberships.create_index([("family_id", 1), ("user_id", 1)], unique=True)
    db.memberships.create_index("account_id", name="one_active_family", unique=True,
                                partialFilterExpression={"status": "active"})
    db.families.create_index([("archived_by_account_id", 1), ("status", 1), ("archived_at", -1)],
                             partialFilterExpression={"archived_by_account_id": {"$exists": True}})
    db.family_invitations.create_index([("family_id", 1), ("issued_at", -1)])
    db.verification_challenges.create_index("expires_at", expireAfterSeconds=0)
    db.auth_identities.create_index([("account_id", 1), ("provider", 1)])
    db.payment_orders.create_index([("account_id", 1), ("created_at", -1)])
    db.payment_orders.create_index([("family_id", 1), ("paid_at", 1)])
    db.payment_orders.create_index("transaction_id", unique=True,
                                   partialFilterExpression={"transaction_id": {"$type": "string"}})
    db.membership_prices.create_index([("online", 1), ("effective_at", -1)])
    db.family_entitlements.create_index([("family_id", 1), ("expires_at", -1)])
    db.capabilities.create_index("expires_at", expireAfterSeconds=0)
    db.biometric_devices.create_index("device", unique=True)
    db.biometric_devices.create_index([("account", 1), ("origin", 1)])
    db.account_sessions.create_index("bio_device", sparse=True)
    db.auth_attempts.create_index("expires_at", expireAfterSeconds=0)
    db.account_sessions.create_index("expires_at", expireAfterSeconds=0)


def account_can_login(account):
    return bool(account and account.get("status") != "disabled" and not account.get("email_activation_pending"))


def end_account():
    if g.account_session:
        registry().account_sessions.delete_one({"_id": g.account_session["_id"]})
    if token := session.get("huawei_setup"):
        registry().capabilities.delete_one({"_id": token_key(token), "kind": "huawei-setup"})
    session.clear()


def start_account(account, *, verified=False):
    if not account_can_login(account):
        return False
    end_account()
    token = secrets.token_urlsafe(32)
    registry().account_sessions.insert_one({
        "_id": token_key(token), "account_id": account["_id"],
        "account_auth_version": account.get("auth_version", 0),
        "verified_at": now() if verified else None,
        "expires_at": now() + current_app.permanent_session_lifetime,
    })
    session.permanent = True
    session["account_session"] = token
    return True


def renew_account_session():
    """Rotate the authenticated device's cookie, leaving other devices independent."""
    root = registry()
    old_key = g.account_session["_id"]
    token = secrets.token_urlsafe(32)
    stamp = now()
    new_key = token_key(token)

    def rotate(transaction):
        old = root.account_sessions.find_one_and_delete(
            {"_id": old_key, "expires_at": {"$gt": stamp}}, session=transaction,
        )
        if not old:
            return None
        new = {**old, "_id": new_key, "expires_at": stamp + current_app.permanent_session_lifetime}
        root.account_sessions.insert_one(new, session=transaction)
        return new

    with root.client.start_session() as transaction:
        renewed = transaction.with_transaction(rotate)
    if renewed:
        session["account_session"] = token
        session.modified = True
        g.account_session = renewed
    return renewed


def visible_members(query=None):
    parent_ids = [{"_id": g.membership["user_id"]}]
    if g.membership["role"] == "owner":
        parent_ids.append({"managed_parent": True})
    return {"status": {"$ne": "inactive"}, "$or": [
        {"role": "kid"}, {"role": "parent", "$or": parent_ids},
    ], **(query or {})}


def needs_account_setup(account):
    return bool(account.get("huawei_setup_pending") or (not account.get("onboarding_required") and not account.get("username")))


def generated_username():
    return "questly-" + secrets.token_hex(8)


def profile_ready(account):
    if not account_can_login(account) or not account.get("username") or needs_account_setup(account):
        return False
    if not account.get("onboarding_required"):
        return True
    return bool(account.get("phone_verified_at") and (
        account.get("email_verified_at") or not current_app.config["REQUIRE_VERIFIED_EMAIL"]))


def current_membership(root, account_id, *, transaction=None):
    if transaction is None:
        active = root.memberships.find_one({"account_id": account_id, "status": "active"})
        if active:
            return active
    matches = list(root.memberships.find({"account_id": account_id, **LIVE_MEMBERSHIP},
                                         session=transaction).limit(2))
    if len(matches) > 1:
        raise ValueError("账号存在冲突的家庭关系，请联系管理员。")
    return matches[0] if matches else None


def lock_account(root, account_id, transaction):
    return root.accounts.find_one_and_update(
        {"_id": account_id, "status": {"$ne": "disabled"}},
        {"$inc": {"family_revision": 1}}, session=transaction,
    )


def create_family(account_id, name, timezone_name, display_name, pin):
    root = registry()
    family_id = ObjectId()
    user_id = ObjectId()
    db = family_db(family_id)
    owner = {"_id": user_id, "role": "parent", "name": display_name, "avatar": "🧑",
             "status": "active", "created_at": now(), **pin_fields(pin)}
    try:
        ensure_indexes(db)

        def create(transaction):
            if not profile_ready(lock_account(root, account_id, transaction)) or current_membership(
                root, account_id, transaction=transaction
            ):
                return False
            root.families.insert_one({"_id": family_id, "created_at": now(), "created_by_account_id": account_id,
                                      "status": "active"}, session=transaction)
            root.memberships.insert_one({
                "family_id": family_id, "account_id": account_id, "user_id": user_id, "role": "owner",
                "status": "active",
            }, session=transaction)
            db.users.insert_one(owner, session=transaction)
            db.family_settings.update_one({"_id": "family"}, {"$set": {
                "family_name": name, "timezone": timezone_name,
            }}, session=transaction)
            return True

        with root.client.start_session() as transaction:
            created = transaction.with_transaction(create)
    except Exception:
        if not root.families.find_one({"_id": family_id}):
            root.client.drop_database(db.name)
        raise
    if not created:
        root.client.drop_database(db.name)
        return None
    return family_id


DEFAULT_INVITE_HOURS = 72
MAX_INVITE_HOURS = 30 * 24


def invitation_hours(policy):
    hours = (policy or {}).get("hours")
    return hours if type(hours) is int and 1 <= hours <= MAX_INVITE_HOURS else DEFAULT_INVITE_HOURS


def managed_parent(family_id, user_id, *, transaction=None):
    return family_db(family_id).users.find_one({
        "_id": user_id, "role": "parent", "managed_parent": True, "status": {"$ne": "inactive"},
    }, session=transaction)


def issue_invitation(family_id, account_id, *, parent_id=None):
    root = registry()
    code = secrets.token_urlsafe(18)

    def issue(transaction):
        account = lock_account(root, account_id, transaction)
        member = current_membership(root, account_id, transaction=transaction)
        family = root.families.update_one({"_id": family_id, **OPEN_FAMILY},
                                          {"$inc": {"members_revision": 1}}, session=transaction)
        if not account or not member or member["family_id"] != family_id or member["role"] not in ("owner", "parent") or not family.matched_count:
            raise ValueError("只有当前家庭的有效家长可以发出邀请。")
        policy = root.feature_policies.find_one({"_id": "family_invites"}, session=transaction)
        if policy and not policy.get("enabled", True):
            raise ValueError("家庭邀请暂时停用。")
        created = now()
        invite = {
            "_id": token_key(code), "family_id": family_id, "issued_by": account_id,
            "issued_at": created, "expires_at": created + timedelta(hours=invitation_hours(policy)),
            "status": "open",
        }
        if parent_id is not None:
            parent = managed_parent(family_id, parent_id, transaction=transaction)
            if not parent or not parent.get("pin_hash") or root.memberships.find_one(
                {"family_id": family_id, "user_id": parent_id}, session=transaction
            ):
                raise ValueError("该家长身份已变更，请刷新后重试。")
            invite.update(parent_id=parent_id, parent_version=parent.get("auth_version", 0))
            root.family_invitations.update_many(
                {"family_id": family_id, "parent_id": parent_id, "status": "open"},
                {"$set": {"status": "revoked"}}, session=transaction)
        root.family_invitations.insert_one(invite, session=transaction)

    with root.client.start_session() as handle:
        handle.with_transaction(issue)
    return code


def _claim_parent(root, invite, account, old_pin, new_pin, fields, transaction):
    family_id, parent_id = invite["family_id"], invite["parent_id"]
    parent = managed_parent(family_id, parent_id, transaction=transaction)
    if (not parent or parent.get("auth_version", 0) != invite["parent_version"]
            or not valid_pin(old_pin) or not verify_member_pin(parent, old_pin)):
        raise ValueError("原家长 PIN 不正确或关联邀请已失效。")
    if old_pin == new_pin:
        raise ValueError("请设置不同于原家长 PIN 的新 PIN。")
    # Keep the original document and all references to it. No account can inherit
    # another binding or accidentally fall back to creating a new parent.
    db = family_db(family_id)
    db.users.update_one({"_id": parent_id}, {
        "$set": fields, "$unset": {"managed_parent": ""}, "$inc": {"auth_version": 1},
    }, session=transaction)
    root.memberships.insert_one({"account_id": account["_id"], "family_id": family_id,
                                 "user_id": parent_id, "role": "parent", "status": "active"}, session=transaction)
    root.account_sessions.update_many({"family_id": family_id, "uid": parent_id},
        {"$unset": {"family_id": "", "uid": "", "auth_version": ""}}, session=transaction)


def join_family(account_id, code, display_name, pin, *, old_pin=None):
    root = registry()
    key = token_key(code)
    if not valid_pin(pin):
        raise ValueError("请设置 4 至 6 位数字 PIN。")
    create_pin = pin_fields(pin)

    def join(transaction):
        account = lock_account(root, account_id, transaction)
        if not profile_ready(account):
            raise ValueError("请先完成账号资料。")
        invite = root.family_invitations.find_one({"_id": key}, session=transaction)
        member = current_membership(root, account_id, transaction=transaction)
        if (member and invite and invite.get("used_by") == account_id
                and invite["family_id"] == member["family_id"]):
            return member["family_id"]
        if member:
            raise ValueError("请先解绑当前家庭。")
        if not invite or invite["status"] != "open" or invite["expires_at"] <= now():
            raise ValueError("邀请码无效、已使用或已过期。")
        if root.feature_policies.find_one({"_id": "family_invites", "enabled": False}, session=transaction):
            raise ValueError("家庭邀请暂时停用。")
        family_id = invite["family_id"]
        family = root.families.update_one({"_id": family_id, **OPEN_FAMILY},
                                          {"$inc": {"members_revision": 1}}, session=transaction)
        issuer = root.memberships.find_one({"account_id": invite["issued_by"], "family_id": family_id,
                                            **LIVE_MEMBERSHIP}, session=transaction)
        enabled_issuer = root.accounts.find_one({"_id": invite["issued_by"], "status": {"$ne": "disabled"}},
                                                 session=transaction)
        if not family.matched_count or not issuer or issuer["role"] not in ("owner", "parent") or not enabled_issuer:
            raise ValueError("邀请码已失效。")
        consumed = root.family_invitations.update_one(
            {"_id": key, "status": "open", "expires_at": {"$gt": now()}},
            {"$set": {"status": "used", "used_at": now(), "used_by": account_id}}, session=transaction,
        )
        if not consumed.matched_count:
            raise ValueError("邀请码已失效。")
        prior = root.memberships.find_one({"account_id": account_id, "family_id": family_id}, session=transaction)
        if "parent_id" in invite:
            if prior or root.memberships.find_one({"family_id": family_id, "user_id": invite["parent_id"]},
                                                   session=transaction):
                raise ValueError("账号或家长身份已有历史绑定，无法合并。")
            _claim_parent(root, invite, account, old_pin or "", pin, create_pin, transaction)
        elif old_pin is not None or not 1 <= len(display_name) <= 40:
            raise ValueError("请填写称呼并确认普通家庭邀请。")
        elif prior:
            root.memberships.update_one({"_id": prior["_id"]},
                                        {"$set": {"status": "active"}, "$unset": {"left_at": ""}}, session=transaction)
            family_db(family_id).users.update_one(
                {"_id": prior["user_id"]}, {"$set": {"status": "active", "name": display_name, **create_pin},
                                         "$inc": {"auth_version": 1}}, session=transaction)
        else:
            user_id = family_db(family_id).users.insert_one({
                "role": "parent", "name": display_name, "avatar": "🧑", "status": "active",
                "created_at": now(), **create_pin,
            }, session=transaction).inserted_id
            root.memberships.insert_one({"account_id": account_id, "family_id": family_id,
                                         "user_id": user_id, "role": "parent", "status": "active"}, session=transaction)
        return family_id

    with root.client.start_session() as session_handle:
        return session_handle.with_transaction(join)


def leave_family(account_id, family_id):
    root = registry()

    def leave(transaction):
        account = lock_account(root, account_id, transaction)
        member = current_membership(root, account_id, transaction=transaction)
        if not member or member["family_id"] != family_id:
            return
        family = root.families.update_one({"_id": family_id, **OPEN_FAMILY},
                                         {"$inc": {"members_revision": 1}}, session=transaction)
        if not account or not family.matched_count or member["role"] not in ("owner", "parent"):
            raise ValueError("当前家庭无法解绑，请刷新后重试。")
        remaining = root.memberships.find({"family_id": family_id, "account_id": {"$ne": account_id},
                                           "role": {"$in": ["owner", "parent"]}, **LIVE_MEMBERSHIP},
                                          session=transaction)
        archive = not any(root.accounts.find_one({"_id": row["account_id"], "status": {"$ne": "disabled"}},
                                                 session=transaction) for row in remaining)
        stamp = now()
        membership_scope = {"_id": member["_id"]}
        parents = [member["user_id"]]
        issuer_scope = {"issued_by": account_id}
        account_scope = {"account_id": account_id}
        if archive:
            membership_scope = {"family_id": family_id, **LIVE_MEMBERSHIP}
            parents = root.memberships.distinct("user_id", membership_scope, session=transaction)
            issuer_scope = account_scope = {}
            root.families.update_one({"_id": family_id}, {"$set": {
                "status": "archived", "archived_at": stamp, "archived_by_account_id": account_id,
            }}, session=transaction)
        root.memberships.update_many(membership_scope, {"$set": {"status": "left", "left_at": stamp}},
                                     session=transaction)
        family_db(family_id).users.update_many({"_id": {"$in": parents}},
            {"$set": {"status": "inactive"}, "$inc": {"auth_version": 1}}, session=transaction)
        root.family_invitations.update_many({"family_id": family_id, "status": "open", **issuer_scope},
                                            {"$set": {"status": "revoked"}}, session=transaction)
        root.account_sessions.update_many({"family_id": family_id, **account_scope},
            {"$unset": {"family_id": "", "uid": "", "auth_version": ""}}, session=transaction)

    with root.client.start_session() as session_handle:
        session_handle.with_transaction(leave)


def archived_families(account_id):
    """List only voluntary last-parent archives, without loading member data."""
    rows = registry().families.find({
        "archived_by_account_id": account_id, "status": "archived",
        "archived_at": {"$type": "date"}, "members_revision": {"$exists": True},
    }, {"archived_at": 1, "members_revision": 1}).sort("archived_at", -1)
    result = []
    for row in rows:
        settings = family_db(row["_id"]).family_settings.find_one({"_id": "family"}, {"family_name": 1})
        if settings:
            result.append({**row, "name": settings.get("family_name") or "我的家庭"})
    return result


class RestoreDenied(ValueError):
    """The selected archive or either credential could not be verified."""


def restore_family(account_session, family_id, revision, password, pin):
    """Rebind only the last parent who explicitly archived this revision."""
    root = registry()
    account_id = account_session["account_id"]
    if not family_id or not valid_pin(pin) or not 0 < len(password) <= 128:
        raise RestoreDenied()

    def restore(tx):
        account = lock_account(root, account_id, tx)
        if not profile_ready(account) or current_membership(root, account_id, transaction=tx):
            raise RestoreDenied()
        if not root.account_sessions.find_one({
            "_id": account_session["_id"], "account_id": account_id, "expires_at": {"$gt": now()},
            "account_auth_version": account.get("auth_version", 0), "needs_confirmation": {"$ne": True},
        }, {"_id": 1}, session=tx):
            raise RestoreDenied()

        criteria = {"_id": family_id, "status": "archived", "archived_by_account_id": account_id,
                    "archived_at": {"$type": "date"}, "members_revision": revision}
        family = root.families.find_one(criteria, session=tx)
        if not family or root.memberships.find_one({"family_id": family_id, **LIVE_MEMBERSHIP}, session=tx):
            raise RestoreDenied()
        member = root.memberships.find_one({
            "family_id": family_id, "account_id": account_id, "status": "left",
            "role": {"$in": ["owner", "parent"]}, "left_at": family["archived_at"],
        }, session=tx)
        if not member or not check_password(account, password):
            raise RestoreDenied()
        db = family_db(family_id)
        parent = db.users.find_one({"_id": member["user_id"], "role": "parent", "status": "inactive",
                                    "managed_parent": {"$ne": True}}, session=tx)
        # Normal PIN login deliberately excludes inactive users. Verify the original
        # hash only after checking this precise archive, account and former membership.
        if (not parent or not parent.get("pin_hash") or not check_password_hash(parent["pin_hash"], pin)
                or not db.family_settings.find_one({"_id": "family"}, {"_id": 1}, session=tx)):
            raise RestoreDenied()

        stamp = now()
        root.families.update_one(criteria, {
            "$set": {"status": "active", "restored_at": stamp}, "$inc": {"members_revision": 1},
            "$unset": {"archived_by_account_id": "", "archived_at": ""},
        }, session=tx)
        root.memberships.update_one({"_id": member["_id"]}, {
            "$set": {"status": "active", "restored_at": stamp}, "$unset": {"left_at": ""},
        }, session=tx)
        db.users.update_one({"_id": parent["_id"]}, {
            "$set": {"status": "active"}, "$inc": {"auth_version": 1},
        }, session=tx)
        root.family_invitations.update_many({"family_id": family_id, "status": "open"},
                                            {"$set": {"status": "revoked"}}, session=tx)
        root.account_sessions.update_many({"$or": [{"family_id": family_id}, {"account_id": account_id}]},
            {"$unset": {"family_id": "", "uid": "", "auth_version": ""}}, session=tx)
        db.audit_logs.insert_one({
            "action": "family.restored", "actor_id": parent["_id"], "actor_role": "parent",
            "account_id": account_id, "family_id": family_id, "membership_role": member["role"],
            "archived_at": family["archived_at"], "created_at": stamp, "archive_revision": revision,
        }, session=tx)

    with root.client.start_session() as handle:
        handle.with_transaction(restore)


def valid_pin(pin):
    return pin.isascii() and pin.isdigit() and 4 <= len(pin) <= 6


def pin_fields(pin):
    return {"pin_hash": generate_password_hash(pin), "pin_length": len(pin)}


def token_key(value):
    return hashlib.sha256(value.encode()).hexdigest()


def issue_handoff(account_id=None, *, huawei_setup=None):
    value = secrets.token_urlsafe(24)
    registry().capabilities.insert_one({
        "_id": token_key(value), "kind": "handoff", "expires_at": now() + timedelta(minutes=1),
        "account_id": account_id,
        **({"huawei_setup": huawei_setup} if huawei_setup else {}),
    })
    return value


def take_handoff(value):
    if not isinstance(value, str) or len(value) != 32:
        return None
    return registry().capabilities.find_one_and_delete({
        "_id": token_key(value), "kind": "handoff", "expires_at": {"$gt": now()},
    })


def start_huawei_setup(draft):
    end_account()
    token = secrets.token_urlsafe(24)
    registry().capabilities.insert_one({"_id": token_key(token), "kind": "huawei-setup",
                                       "expires_at": now() + timedelta(minutes=15), **draft})
    session["huawei_setup"] = token


def load_access():
    g.user = g.account = g.account_session = g.membership = g.family_id = None
    g.huawei_setup = None
    g.is_family_parent = False
    g.family_unavailable = False
    # Public assets never depend on an account, even when the browser includes a cookie.
    if request.endpoint in {"static", "public.favicon", "public.service_worker", "releases.config", "releases.listing"}:
        return
    if setup_token := session.get("huawei_setup"):
        g.huawei_setup = registry().capabilities.find_one({
            "_id": token_key(setup_token), "kind": "huawei-setup", "expires_at": {"$gt": now()},
        })
        if not g.huawei_setup:
            session.pop("huawei_setup", None)
    token = session.get("account_session")
    if not token:
        return
    root = registry()
    g.account_session = root.account_sessions.find_one({
        "_id": token_key(token), "expires_at": {"$gt": now()},
    })
    if not g.account_session or g.account_session.get("needs_confirmation"):
        return
    account_id = g.account_session["account_id"]
    g.account = root.accounts.find_one({"_id": account_id})
    if g.account and (not account_can_login(g.account) or
                      g.account.get("auth_version", 0) != g.account_session.get("account_auth_version", 0)):
        end_account()
        g.account = None
        return
    if g.account:
        current = now()
        cutoff = current - timedelta(minutes=15)
        if not g.account.get("last_active_at") or g.account["last_active_at"] < cutoff:
            root.accounts.update_one({"_id": account_id, "$or": [
                {"last_active_at": None}, {"last_active_at": {"$lt": cutoff}},
            ]}, {"$set": {"last_active_at": current}})
    if not profile_ready(g.account):
        return
    try:
        member = current_membership(root, account_id)
    except ValueError:
        g.family_unavailable = True
        return
    if not member:
        return
    if not root.families.find_one({"_id": member["family_id"], **OPEN_FAMILY}, {"_id": 1}):
        g.family_unavailable = True
        return
    g.membership, g.family_id = member, member["family_id"]
    uid = g.account_session.get("uid")
    if not uid or g.account_session.get("family_id") != g.family_id:
        return
    user = family_db(g.family_id).users.find_one(visible_members({"_id": uid}))
    if (user and user.get("pin_hash")
            and int(user.get("auth_version", 0)) == g.account_session.get("auth_version")):
        g.user = user
        g.is_family_parent = member["role"] in ("owner", "parent") and uid == member["user_id"]
