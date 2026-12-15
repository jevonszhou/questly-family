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
from werkzeug.security import generate_password_hash

from . import email_delivery
from .db import registry
from .families import account_can_login, generated_username, needs_account_setup, start_account, token_key
from .models import now


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class IdentityConflict(ValueError):
    pass


def valid_gateway(url):
    try:
        parts = urlsplit(url)
        return bool(parts.scheme == "https" and parts.hostname and parts.username is None
                    and not parts.fragment and parts.port != 0)
    except (ValueError, TypeError):
        return False


def https_json(url, data=None, headers=None):
    if not valid_gateway(url):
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
    url = current_app.config.get(f"{kind.upper()}_DELIVERY_URL")
    token = (kind == "sms" and current_app.config.get("SMS_DELIVERY_TOKEN")) or current_app.config.get("CONTACT_DELIVERY_TOKEN")
    if url and token and valid_gateway(url):
        return url, token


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
            if provider == "wechat":
                for key, (namespace, subject_type, _) in identities:
                    if root.auth_identities.find_one({
                        "account_id": account["_id"], "provider": provider, "namespace": namespace,
                        "subject_type": subject_type, "_id": {"$ne": key},
                    }, {"_id": 1}, session=transaction):
                        raise IdentityConflict("已关联其他微信身份，请先核对原账号。")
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
        url, token = gateway
        sms = payload["kind"] == "sms"
        if sms:
            signature = current_app.config["SMS_SIGNATURE"]
            template = current_app.config[f"SMS_{payload['purpose'].upper()}_TEMPLATE"]
            if signature:
                payload["signature"] = signature
            if template:
                payload["template_id"] = template
        result = https_json(url, payload, {"Authorization": "Bearer " + token})
        if sms and (not isinstance(result, dict) or result.get("error")
                    or any(result[k] is not True for k in ("accepted", "ok", "success") if k in result)
                    or result.get("code", 0) not in (0, "0", 200, "200", "OK")):
            raise ValueError("SMS delivery rejected")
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
    stamp = now()
    browser = token_key(session["contact_browser"])
    if kind == "sms":
        # Reserve the send before calling the relay so two taps cannot send two codes.
        cooldown = "sms:" + token_key(f"{browser}:{destination}")
        try:
            root.auth_attempts.update_one({"_id": cooldown, "expires_at": {"$lte": stamp}},
                {"$set": {"expires_at": stamp + timedelta(seconds=60), "challenge": challenge_id}}, upsert=True)
        except DuplicateKeyError:
            raise ValueError("短信已发送，请等待 60 秒后再试。") from None
    root.verification_challenges.insert_one({
        "_id": challenge_id, "kind": kind, "purpose": purpose, "destination": destination,
        "browser": browser, "account_id": owner,
        "resend_after": stamp + timedelta(seconds=60) if kind == "sms" else None,
        "proof": _proof(code, challenge_id), "expires_at": stamp + timedelta(minutes=10),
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
        if kind == "sms":
            root.auth_attempts.delete_one({"_id": cooldown, "challenge": challenge_id})
        raise ValueError("验证码发送失败，请稍后重试。") from error
    if kind == "sms":
        previous = session.get("sms_challenge" if purpose == "login" else "profile_phone")
        if previous:
            root.verification_challenges.delete_one({"_id": previous, "browser": browser, "kind": kind,
                                                      "purpose": purpose, "account_id": owner})
    return challenge_id


def request_password_reset(email, response):
    """Bind a fresh code to this browser and the current verified email owner."""
    root = registry()
    challenges = root.verification_challenges
    if previous := session.get("password_reset"):
        challenges.delete_one({"_id": previous, "purpose": "password-reset"})
    # The cookie and the response must look the same for every email address.
    challenge_id = session["password_reset"] = secrets.token_urlsafe(24)
    account = root.accounts.find_one({"email": email}, {
        "status": 1, "email_activation_pending": 1, "email_verified_at": 1,
        "auth_version": 1, "password_hash": 1,
    })
    if not account_can_login(account) or not account.get("email_verified_at") or not account.get("password_hash"):
        return
    code = f"{secrets.randbelow(1000000):06d}"
    challenges.insert_one({
        "_id": challenge_id, "kind": "email", "purpose": "password-reset", "destination": email,
        "account_id": account["_id"], "auth_version": account.get("auth_version", 0),
        "proof": _proof(code, challenge_id), "attempts": 0, "expires_at": now() + timedelta(minutes=10),
    })
    app = current_app._get_current_object()

    # Keep SMTP latency and delivery errors out of the public response.
    @response.call_on_close
    def deliver():
        with app.app_context():
            try:
                _deliver_contact({"kind": "email", "purpose": "password-reset", "destination": email, "code": code})
            except Exception:
                challenges.delete_one({"_id": challenge_id})
                app.logger.warning("Password reset email could not be sent")


def reset_password(email, code, password):
    root = registry()
    challenge_id = session.get("password_reset")
    if not challenge_id:
        return False
    # Count guesses outside the transaction, including wrong addresses. Replaying
    # an old signed session cookie cannot reset the counter.
    query = {"_id": challenge_id, "purpose": "password-reset", "kind": "email"}
    challenge = root.verification_challenges.find_one_and_update(
        {**query, "expires_at": {"$gt": now()}, "attempts": {"$lt": 6}}, {"$inc": {"attempts": 1}})
    if not challenge or challenge["destination"] != email or not hmac.compare_digest(
            challenge["proof"], _proof(code, challenge_id)):
        return False
    password_hash = generate_password_hash(password)
    account_id = challenge["account_id"]
    version = challenge["auth_version"]

    def change(transaction):
        used = root.verification_challenges.find_one_and_delete(
            {**query, "expires_at": {"$gt": now()}, "proof": challenge["proof"]}, session=transaction)
        if not used:
            return False
        updated = root.accounts.update_one({
            "_id": account_id, "email": email, "email_verified_at": {"$ne": None},
            "auth_version": version if version else {"$in": [0, None]},
            "status": {"$ne": "disabled"}, "email_activation_pending": {"$ne": True},
        }, {"$set": {"password_hash": password_hash}, "$inc": {"auth_version": 1}}, session=transaction)
        if not updated.matched_count:
            return False
        root.account_sessions.delete_many({"account_id": account_id}, session=transaction)
        root.capabilities.delete_many({"account_id": account_id, "kind": "handoff"}, session=transaction)
        return True

    with root.client.start_session() as handle:
        return handle.with_transaction(change)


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
