"""Verified contact and third-party identities for Questly accounts."""

import hashlib
import hmac
import json
import secrets
from datetime import timedelta
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from bson import ObjectId
from flask import current_app, g, session
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from . import email_delivery
from .db import registry
from .families import account_can_login, generated_username, needs_account_setup, start_account, token_key
from .models import now


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class IdentityConflict(ValueError):
    pass


def https_json(url, data=None, headers=None):
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password or parts.fragment:
        raise ValueError("Invalid HTTPS destination")
    body = json.dumps(data).encode() if data is not None else None
    request = Request(url, data=body, headers={"Content-Type": "application/json", **(headers or {})})
    with build_opener(NoRedirect()).open(request, timeout=8) as response:
        raw = response.read(65536)
    return json.loads(raw) if raw else {}


def delivery_enabled(kind):
    return bool(current_app.config.get("CONTACT_SENDER") or _delivery_gateway(kind)
                or (kind == "email" and email_delivery.enabled()))


def _delivery_gateway(kind):
    return current_app.config.get("CONTACT_DELIVERY_TOKEN") and current_app.config.get(f"{kind.upper()}_DELIVERY_URL")


def verified_recently():
    verified = g.account_session.get("verified_at") if g.account_session else None
    return bool(verified and verified > now() - timedelta(minutes=15))


def create_account(root, document, transaction=None):
    policy = root.feature_policies.find_one({"_id": "registration"}, session=transaction)
    if policy and not policy.get("enabled", True):
        raise ValueError("系统暂未开放新账号注册。")
    account = {"_id": ObjectId(), "created_at": now(), "onboarding_required": True,
               "username": generated_username(), **document}
    root.accounts.insert_one(account, session=transaction)
    return account


def phone_account(phone):
    root = registry()
    account = root.accounts.find_one({"phone": phone})
    if not account:
        try:
            return create_account(root, {"phone": phone, "phone_verified_at": now()}), True
        except DuplicateKeyError:
            account = root.accounts.find_one({"phone": phone})
    if not account or not account.get("phone_verified_at"):
        raise ValueError("请先用原有登录方式登录，再验证该手机号。")
    return account, False


def _identity_key(provider, namespace, subject_type, subject):
    return token_key(json.dumps([provider, namespace, subject_type, subject], ensure_ascii=False))


def social_account(provider, aliases, *, bind_to=None, lookup_only=False, registration=None, db_session=None):
    root = registry()
    identities = [(_identity_key(provider, *alias), alias) for alias in aliases]
    union_id = aliases[0][2] if provider == "huawei" else None

    def save(transaction):
        rows = list(root.auth_identities.find({"_id": {"$in": [key for key, _ in identities]}}, session=transaction))
        owners = {row["account_id"] for row in rows}
        if union_id:
            legacy = root.accounts.find_one({"huawei_union_id": union_id}, session=transaction)
            if legacy:
                owners.add(legacy["_id"])
        if bind_to:
            owners.add(bind_to)
        if len(owners) > 1:
            raise IdentityConflict("此登录方式已属于其他账号，请登录原账号处理。")
        if owners:
            account = root.accounts.find_one({"_id": next(iter(owners))}, session=transaction)
            if not account_can_login(account):
                raise ValueError("该账号暂不可用。")
            if lookup_only:
                return account
            if registration is not None:
                if not needs_account_setup(account):
                    raise IdentityConflict("此华为账号已完成绑定，请返回登录页。")
                unset = {"huawei_setup_pending": "", "pending_phone": "", "pending_email": ""}
                for name in ("phone_verified_at", "email_verified_at"):
                    if name not in registration:
                        unset[name] = ""
                account = root.accounts.find_one_and_update({"_id": account["_id"]},
                    {"$set": {**registration, "huawei_union_id": union_id}, "$inc": {"auth_version": 1},
                     "$unset": unset}, return_document=ReturnDocument.AFTER, session=transaction)
            elif bind_to:
                changes = {"$inc": {"identity_revision": 1}}
                if union_id:
                    if account.get("huawei_union_id") not in (None, union_id) or root.auth_identities.find_one({
                        "account_id": bind_to, "provider": "huawei", "_id": {"$ne": identities[0][0]},
                    }, session=transaction):
                        raise IdentityConflict("当前 Questly 账号已关联另一个华为账号。")
                    # The existing unique field also protects sign-in through the legacy Huawei flow.
                    changes["$set"] = {"huawei_union_id": union_id}
                root.accounts.update_one({"_id": bind_to}, changes, session=transaction)
        else:
            if lookup_only:
                return None
            fields = {**registration, "huawei_union_id": union_id} if registration is not None else {}
            account = create_account(root, fields, transaction)
        existing = {row["_id"] for row in rows}
        for key, (namespace, subject_type, _) in identities:
            if key not in existing:
                root.auth_identities.insert_one({"_id": key, "provider": provider, "namespace": namespace,
                                                 "subject_type": subject_type, "account_id": account["_id"],
                                                 "created_at": now()}, session=transaction)
        return account

    if db_session is not None:
        return save(db_session)
    for _ in range(3):
        try:
            with root.client.start_session() as handle:
                return handle.with_transaction(save)
        except DuplicateKeyError:
            continue
    raise ValueError("账号正在更新，请重试。")


def finish_huawei_setup(draft, fields):
    root = registry()

    def finish(transaction):
        claim = root.capabilities.find_one_and_delete({
            "_id": draft["_id"], "kind": "huawei-setup", "expires_at": {"$gt": now()},
        }, session=transaction)
        if not claim:
            raise IdentityConflict("华为登录确认已失效，请返回登录页重新授权。")
        policy = root.feature_policies.find_one({"_id": "registration"}, session=transaction)
        if policy and not policy.get("enabled", True):
            raise ValueError("系统暂未开放新账号注册。")
        return social_account("huawei", [("questly", "unionid", claim["union_id"])],
                              registration={**fields, "username": claim["username"], "onboarding_required": False},
                              db_session=transaction)

    with root.client.start_session() as handle:
        return handle.with_transaction(finish)


def unlink_social(provider, account_id, *, phone_usable, wechat_usable, huawei_usable):
    root = registry()

    def unlink(transaction):
        account = root.accounts.find_one_and_update({"_id": account_id, "status": {"$ne": "disabled"}},
                                                   {"$inc": {"auth_version": 1}}, session=transaction)
        if not account:
            raise ValueError("该账号暂不可用。")
        linked = set(root.auth_identities.distinct("provider", {"account_id": account_id}, session=transaction))
        if account.get("huawei_union_id"):
            linked.add("huawei")
        if not (account.get("password_hash") or (phone_usable and account.get("phone_verified_at"))
                or (provider != "wechat" and wechat_usable and "wechat" in linked)
                or (provider != "huawei" and huawei_usable and "huawei" in linked)):
            raise ValueError("请先验证另一种可用的登录方式。")
        root.auth_identities.delete_many({"account_id": account_id, "provider": provider}, session=transaction)
        if provider == "huawei":
            root.accounts.update_one({"_id": account_id}, {"$unset": {"huawei_union_id": ""}}, session=transaction)
        return root.accounts.find_one({"_id": account_id}, session=transaction)

    with root.client.start_session() as handle:
        return handle.with_transaction(unlink)


def _proof(code, challenge_id):
    return hmac.new(current_app.config["SECRET_KEY"].encode(), f"contact:{challenge_id}:{code}".encode(),
                    hashlib.sha256).hexdigest()


def _deliver_contact(payload):
    sender = current_app.config.get("CONTACT_SENDER")
    if sender:
        sender(payload)
    elif gateway := _delivery_gateway(payload["kind"]):
        https_json(gateway, payload, {"Authorization": "Bearer " + current_app.config["CONTACT_DELIVERY_TOKEN"]})
    elif payload["kind"] == "email" and email_delivery.enabled():
        email_delivery.send(payload)
    else:
        raise ValueError("Contact delivery is unavailable")


def send_challenge(kind, destination, purpose, link=None):
    challenge_id = secrets.token_urlsafe(18)
    sends_link = kind == "email" and link is not None
    code = secrets.token_urlsafe(24) if sends_link else f"{secrets.randbelow(1000000):06d}"
    if "contact_browser" not in session:
        session["contact_browser"] = secrets.token_urlsafe(24)
    owner = g.account["_id"] if purpose == "profile" else None
    root = registry()
    root.verification_challenges.insert_one({
        "_id": challenge_id, "kind": kind, "purpose": purpose, "destination": destination,
        "browser": token_key(session["contact_browser"]), "account_id": owner,
        "proof": _proof(code, challenge_id), "expires_at": now() + timedelta(minutes=10),
    })
    payload = {"kind": kind, "destination": destination, "purpose": purpose}
    if sends_link:
        payload["link"] = link(challenge_id, code)
    else:
        payload["code"] = code
    try:
        _deliver_contact(payload)
    except Exception as error:
        root.verification_challenges.delete_one({"_id": challenge_id})
        raise ValueError("验证码发送失败，请稍后重试。") from error
    return challenge_id


def send_activation_link(account, link):
    code = secrets.token_urlsafe(32)
    key = f"email-activation:{account['_id']}"
    proof = _proof(code, key)
    challenges = registry().verification_challenges
    challenges.update_one({"_id": key}, {"$set": {
        "kind": "email", "purpose": "activation-link", "destination": account["email"],
        "proof": proof, "expires_at": now() + timedelta(hours=24),
    }}, upsert=True)
    try:
        _deliver_contact({"kind": "email", "purpose": "activation-link", "destination": account["email"],
                          "link": link(account["_id"], code)})
    except Exception as error:
        challenges.delete_one({"_id": key, "proof": proof})
        raise ValueError("激活邮件发送失败。请稍后重发激活链接。") from error


def activate_email(account_query, code, purpose):
    root = registry()

    def activate(transaction):
        account = root.accounts.find_one({**account_query, "email_activation_pending": True,
                                          "status": {"$ne": "disabled"}}, session=transaction)
        if not account:
            return False
        key = f"email-activation:{account['_id']}"
        claim = root.verification_challenges.find_one_and_delete({
            "_id": key, "kind": "email", "purpose": purpose, "destination": account["email"],
            "proof": _proof(code, key), "expires_at": {"$gt": now()},
        }, session=transaction)
        if not claim:
            return False
        root.accounts.update_one({"_id": account["_id"]},
            {"$set": {"email_verified_at": now()}, "$unset": {"email_activation_pending": ""}}, session=transaction)
        return True

    with root.client.start_session() as handle:
        return handle.with_transaction(activate)


def consume_challenge(challenge_id, code, kind, purpose, *, destination=None, transaction=None):
    if not session.get("contact_browser"):
        return None
    query = {
        "_id": challenge_id, "kind": kind, "purpose": purpose, "proof": _proof(code, challenge_id),
        "browser": token_key(session["contact_browser"]), "expires_at": {"$gt": now()},
        "account_id": g.account["_id"] if purpose == "profile" else None,
    }
    if destination is not None:
        query["destination"] = destination
    return registry().verification_challenges.find_one_and_delete(query, session=transaction)


def save_verified_contact(kind, value):
    root = registry()
    version = g.account.get("auth_version", 0)
    account = root.accounts.find_one_and_update(
        {"_id": g.account["_id"], "status": {"$ne": "disabled"},
         "auth_version": version if version else {"$in": [0, None]}},
        {"$set": {kind: value, f"{kind}_verified_at": now()}, "$inc": {"auth_version": 1},
         "$unset": {f"pending_{kind}": ""}},
        return_document=True,
    )
    if not account or not start_account(account, verified=True):
        raise ValueError("请重新登录后再修改联系方式。")
