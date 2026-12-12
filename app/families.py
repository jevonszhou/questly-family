"""Account sessions and access to isolated family databases."""

import hashlib
import secrets
from datetime import timedelta

from bson import ObjectId
from flask import current_app, g, request, session
from pymongo.errors import DuplicateKeyError
from werkzeug.security import generate_password_hash

from .db import ensure_indexes, family_db, registry
from .models import now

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
    db.auth_attempts.create_index("expires_at", expireAfterSeconds=0)
    db.account_sessions.create_index("expires_at", expireAfterSeconds=0)
    db.account_sessions.create_index([("account_id", 1), ("kind", 1), ("issued_at", -1)])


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


def issue_invitation(family_id, account_id):
    root = registry()
    code = secrets.token_urlsafe(18)

    def issue(transaction):
        account = lock_account(root, account_id, transaction)
        member = current_membership(root, account_id, transaction=transaction)
        family = root.families.update_one({"_id": family_id, **OPEN_FAMILY},
                                          {"$inc": {"members_revision": 1}}, session=transaction)
        if not account or not member or member["family_id"] != family_id or member["role"] not in ("owner", "parent") or not family.matched_count:
            raise ValueError("只有当前家庭的有效家长可以发出邀请。")
        created = now()
        root.family_invitations.insert_one({
            "_id": token_key(code), "family_id": family_id, "issued_by": account_id,
            "issued_at": created, "expires_at": created + timedelta(hours=72), "status": "open",
        }, session=transaction)

    with root.client.start_session() as handle:
        handle.with_transaction(issue)
    return code


def join_family(account_id, code, display_name, pin):
    root = registry()
    key = token_key(code)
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
        if prior:
            root.memberships.update_one({"_id": prior["_id"]}, {"$set": {"status": "active"}}, session=transaction)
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
    if request.blueprint == "api_v1" and (request.method not in ("GET", "HEAD")
                                          or "Authorization" in request.headers):
        # Never fall back to a logged-in browser on an invalid device credential.
        from .views.api_v1.devices import read_device
        g.account_session = read_device()
        if g.account_session:
            resolve_access(registry())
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
    resolve_access(root)


def resolve_access(root):
    account_id = g.account_session["account_id"]
    g.account = root.accounts.find_one({"_id": account_id})
    if g.account and (not account_can_login(g.account) or
                      g.account.get("auth_version", 0) != g.account_session.get("account_auth_version", 0)):
        if g.account_session.get("kind") == "device":
            root.account_sessions.delete_one({"_id": g.account_session["_id"]})
            g.account_session = None
        else:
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
    if g.account_session.get("kind") == "device" and (
            member.get("status") != "active" or member["family_id"] != g.account_session.get("family_id")
            or member["user_id"] != g.account_session.get("parent_id")):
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
