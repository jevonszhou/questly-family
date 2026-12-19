"""Device-key login. System biometrics gate signing on the phone, never in Flask."""

import base64
import binascii
import secrets
from datetime import timedelta
from urllib.parse import urlsplit

from bson import ObjectId
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from flask import Blueprint, abort, current_app, g, request, session, url_for
from pymongo.errors import DuplicateKeyError

from ..db import family_db, registry
from ..families import OPEN_FAMILY, profile_ready, token_key, valid_pin
from ..models import check_password, now, oid, verify_member_pin
from .auth import _rate_limited

bp = Blueprint("biometric", __name__, url_prefix="/biometric")
METHODS = ("fingerprint", "face")


@bp.before_request
def protect():
    origin = current_app.config["PUBLIC_ORIGIN"]
    if not origin or request.headers.get("Origin") != origin:
        abort(403)
    # Some TLS proxies forward only the hostname. The browser Origin above
    # must still include the exact configured external port.
    public = urlsplit(origin)
    upstream = request.host_url.rstrip("/")
    if upstream != origin and not (
        public.scheme == "https" and public.port and upstream == f"https://{public.hostname}"
    ):
        abort(403)
    if (request.content_length or 0) > 4096 or not request.is_json:
        abort(400)
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or any(not isinstance(v, str) for v in data.values()):
        abort(400)
    g.bio = data
    g.bio_origin = origin
    if _rate_limited(registry(), "bio-" + request.endpoint, "", limit=240):
        abort(429)


def owner():
    if not g.is_family_parent or not g.user or g.user["role"] != "parent":
        abort(403)
    return g.account["_id"]


def version(doc):
    return doc.get("auth_version", 0)


def verify_owner(*, password=True, pin=False):
    account_id = owner()
    if _rate_limited(registry(), "bio-owner", str(account_id), limit=16, global_scope=True):
        abort(429)
    if password:
        value = g.bio.get("password", "")
        if not 0 < len(value) <= 128 or not check_password(g.account, value):
            abort(403)
    if pin:
        value = g.bio.get("pin", "")
        if not valid_pin(value) or not verify_member_pin(g.user, value):
            abort(403)


def device_key():
    # Random installation secret, never a public device identifier or a hardware serial.
    value = g.bio.get("device", "")
    if len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
        abort(400)
    return token_key(g.bio_origin + "/" + value)


def find_device():
    return registry().biometric_devices.find_one({"device": device_key(), "origin": g.bio_origin})


def grant_for(family_id, member):
    return {"family": family_id, "uid": member["_id"], "version": version(member)}


def target(binding, tx=None):
    grant = binding.get("grant")
    if not grant:
        return None
    root = registry()
    membership = root.memberships.find_one({
        "account_id": binding["account"], "family_id": grant["family"], "user_id": grant["uid"],
        "role": {"$in": ["owner", "parent"]}, "status": "active",
    }, session=tx)
    if not membership or not root.families.find_one({"_id": grant["family"], **OPEN_FAMILY}, session=tx):
        return None
    db = family_db(grant["family"])
    member = db.users.find_one({"_id": grant["uid"], "role": "parent", "status": {"$ne": "inactive"}},
                               session=tx)
    if not member or not member.get("pin_hash") or version(member) != grant["version"]:
        return None
    settings = db.family_settings.find_one({"_id": "family"}, session=tx) or {}
    return {"family": settings.get("family_name", ""), "name": member["name"], "uid": str(member["_id"])}


def active_account(binding, tx=None):
    account = registry().accounts.find_one({"_id": binding["account"]}, session=tx)
    if profile_ready(account) and version(account) == binding["version"]:
        return account
    return None


@bp.post("/devices")
def devices():
    query = {"account": owner(), "version": version(g.account), "origin": g.bio_origin}
    rows = registry().biometric_devices.find(query).sort("used", -1)
    return {"devices": [{"id": str(row["_id"]), "title": row["title"], "used": row["used"].isoformat(),
                         "methods": list(row["keys"]), "target": target(row)} for row in rows]}


@bp.post("/status")
def status():
    row = find_device()
    account = active_account(row) if row else None
    if not account:
        if row:
            revoke(registry(), row)
        return {"methods": [], "clear": True}
    if g.account and g.account["_id"] != account["_id"]:
        return {"foreign": True}
    if g.account and not g.account_session.get("bio_device"):
        # A conventional login on a bound phone must also respect remote removal and logout.
        registry().account_sessions.update_one({"_id": g.account_session["_id"], "bio_device": None},
                                               {"$set": {"bio_device": row["_id"]}})
    profile = target(row)
    if row.get("grant") and not profile:
        # Never let a stale grant resurface after a PIN reset or a membership change.
        revision = secrets.token_hex(16)
        updated = registry().biometric_devices.update_one(
            {"_id": row["_id"], "revision": row["revision"]},
            {"$unset": {"grant": ""}, "$set": {"revision": revision}})
        if not updated.matched_count:
            abort(409)
        row["revision"] = revision
    return {"id": str(row["_id"]), "revision": str(row["revision"]), "methods": list(row["keys"]),
            "target": profile, "label": account["username"][:2] + "***"}


def require_current(row):
    if not row or str(row["_id"]) != g.bio.get("id") or str(row["revision"]) != g.bio.get("revision"):
        abort(409)
    if g.account and g.account["_id"] != row["account"]:
        abort(403)


@bp.post("/challenge")
def challenge():
    action, method = g.bio.get("action"), g.bio.get("method")
    if method not in METHODS or action not in ("bind", "enable", "login", "direct", "unlock"):
        abort(400)
    row = find_device()
    if row or action != "bind":
        require_current(row)
    if row and not active_account(row):
        abort(409)
    if action == "bind":
        if row and method in row["keys"]:
            abort(409)
        verify_owner(pin=True)
        if g.bio.get("personal") != "yes":
            abort(400)
        if row and row.get("grant") and (row["grant"] != grant_for(g.family_id, g.user)
                                         or g.bio.get("extend") != "yes"):
            abort(409)
    elif method not in row["keys"]:
        abort(409)
    elif action == "enable":
        verify_owner(password=False, pin=True)
        if row.get("grant"):
            abort(409)
    elif action == "unlock":
        if g.user or not g.account or not g.family_id or str(g.membership["user_id"]) != g.bio.get("uid"):
            abort(403)
    elif g.account or g.huawei_setup:
        abort(409)
    scope = None
    if action in ("unlock", "direct"):
        scope = target(row)
        if (not scope or scope["uid"] != g.bio.get("uid") or
                (action == "unlock" and g.family_id != row["grant"]["family"])):
            abort(409)
    root = registry()
    nonce = secrets.token_urlsafe(32)
    root.capabilities.insert_one({
        "_id": token_key(nonce), "kind": "biometric", "expires_at": now() + timedelta(seconds=90),
        "origin": g.bio_origin, "csrf": token_key(session["_csrf"]),
        "session": g.account_session["_id"] if g.account else None,
        "device": device_key(), "action": action, "method": method,
        "account": row["account"] if row else g.account["_id"],
        "version": row["version"] if row else version(g.account),
        "revision": row["revision"] if row else None, "scope": scope,
        "member": grant_for(g.family_id, g.user) if action in ("bind", "enable") else None,
        "title": g.bio.get("title", "").strip()[:36] or "HarmonyOS",
    })
    return {"nonce": nonce}


def decode(field):
    try:
        return base64.b64decode(g.bio.get(field, ""), validate=True)
    except (ValueError, binascii.Error):
        abort(400)


def verify_proof(der, nonce):
    try:
        public = serialization.load_der_public_key(der)
        if not isinstance(public, ec.EllipticCurvePublicKey) or not isinstance(public.curve, ec.SECP256R1):
            abort(400)
        public.verify(decode("signature"), ("Questly/v1/" + nonce).encode(), ec.ECDSA(hashes.SHA256()))
        return public.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    except (ValueError, UnsupportedAlgorithm, InvalidSignature):
        abort(403)


@bp.post("/finish")
def finish():
    root = registry()
    nonce = g.bio.get("nonce", "")
    item = root.capabilities.find_one_and_delete({
        "_id": token_key(nonce), "kind": "biometric", "expires_at": {"$gt": now()},
        "origin": g.bio_origin, "csrf": token_key(session["_csrf"]), "device": device_key(),
        "session": g.account_session["_id"] if g.account else None,
    })
    if not item:
        abort(409)
    action, method = item["action"], item["method"]
    row = find_device()
    if item["revision"] != (row and row["revision"]):
        abort(409)
    if action in ("bind", "enable"):
        if owner() != item["account"] or grant_for(g.family_id, g.user) != item["member"]:
            abort(403)
    if action == "unlock" and (g.user or not g.account or g.family_id != row["grant"]["family"]
                               or g.membership["user_id"] != row["grant"]["uid"]):
        abort(403)
    key = verify_proof(decode("publicKey") if action == "bind" else row["keys"][method], nonce)
    revision = secrets.token_hex(16)
    token = secrets.token_urlsafe(32)
    device_id = row["_id"] if row else ObjectId()

    def commit(tx):
        if not active_account(item, tx):
            abort(403)
        if item["member"] and not target({"account": item["account"], "grant": item["member"]}, tx):
            abort(409)
        if action in ("direct", "unlock") and target(row, tx) != item["scope"]:
            abort(409)
        if item["session"]:
            current = root.account_sessions.find_one({"_id": item["session"], "account_id": item["account"],
                                                      "expires_at": {"$gt": now()}}, session=tx)
            if not current or (item["member"] and (current.get("uid") != item["member"]["uid"]
                               or current.get("auth_version") != item["member"]["version"])):
                abort(409)
            if action == "unlock" and current.get("uid"):
                abort(409)
        changes = {"used": now()}
        if action == "bind":
            changes["keys." + method] = key
            changes["revision"] = revision
        if action == "enable":
            changes.update(grant=item["member"], revision=revision)
        if row:
            result = root.biometric_devices.update_one(
                {"_id": device_id, "revision": item["revision"]}, {"$set": changes}, session=tx)
            if not result.matched_count:
                abort(409)
        else:
            root.biometric_devices.insert_one({
                "_id": device_id, "device": item["device"], "origin": item["origin"],
                "account": item["account"], "version": item["version"], "title": item["title"],
                "used": now(), "keys": {method: key}, "revision": revision,
            }, session=tx)
        if action in ("bind", "enable"):
            root.account_sessions.update_one({"_id": item["session"]},
                                             {"$set": {"bio_device": device_id}}, session=tx)
            return
        if item["session"]:
            root.account_sessions.delete_one({"_id": item["session"]}, session=tx)
        record = {"_id": token_key(token), "account_id": item["account"], "bio_device": device_id,
                  "account_auth_version": item["version"], "verified_at": None,
                  "expires_at": now() + current_app.permanent_session_lifetime}
        if action in ("direct", "unlock"):
            grant = row["grant"]
            record.update(family_id=grant["family"], uid=grant["uid"], auth_version=grant["version"])
        root.account_sessions.insert_one(record, session=tx)

    try:
        with root.client.start_session() as tx:
            tx.with_transaction(commit)
    except DuplicateKeyError:
        abort(409)
    if action in ("bind", "enable"):
        return {"ok": True}
    session.clear()
    session.permanent = True
    session["account_session"] = token
    return {"next": url_for("public.who" if action == "login" else "parent.dashboard")}


def revoke(root, row, keep_session=None):
    def remove(tx):
        deleted = root.biometric_devices.delete_one({"_id": row["_id"], "account": row["account"]}, session=tx)
        if deleted.deleted_count:
            query = {"bio_device": row["_id"]}
            if keep_session:
                query["_id"] = {"$ne": keep_session}
                root.account_sessions.update_one({"_id": keep_session, "bio_device": row["_id"]},
                                                 {"$unset": {"bio_device": ""}}, session=tx)
            root.account_sessions.delete_many(query, session=tx)
    with root.client.start_session() as tx:
        tx.with_transaction(remove)


def revoke_on_logout():
    device = (g.account_session or {}).get("bio_device")
    if device and g.account:
        revoke(registry(), {"_id": device, "account": g.account["_id"]})


@bp.post("/remove")
def remove():
    root = registry()
    verify_owner()
    row = root.biometric_devices.find_one({"_id": oid(g.bio.get("id", "")), "account": owner(),
                                           "origin": g.bio_origin})
    if not row:
        abort(404)
    here = g.account_session.get("bio_device") == row["_id"]
    revoke(root, row)
    if here:
        session.clear()
    return {"ok": True, "logout": here}


@bp.post("/disable")
def disable():
    owner()
    row = find_device()
    require_current(row)
    method = g.bio.get("method")
    if method in METHODS and method in row["keys"]:
        if len(row["keys"]) == 1:
            revoke(registry(), row, keep_session=g.account_session["_id"])
            return {"ok": True}
        field = "keys." + method
    elif method == "parent":
        field = "grant"
    else:
        abort(400)
    result = registry().biometric_devices.update_one(
        {"_id": row["_id"], "revision": row["revision"]},
        {"$unset": {field: ""}, "$set": {"revision": secrets.token_hex(16)}})
    if not result.matched_count:
        abort(409)
    return {"ok": True}
