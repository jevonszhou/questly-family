"""Rotating credentials, bound to one account membership and one device."""
import re
import secrets
from datetime import timedelta

from bson import ObjectId
from flask import abort, g, jsonify, request

from ...db import get_db, registry
from ...families import OPEN_FAMILY, current_membership, profile_ready, token_key, valid_pin, visible_members
from ...models import check_password, now, oid, verify_member_pin
from .. import reports
from ..auth import _rate_limited, login_candidate
from . import bp
from .common import payload, string

ACCESS_SECONDS = 900


def is_secure():
    return request.is_secure or (request.remote_addr in ("127.0.0.1", "::1") and
                                 request.host.split(":")[0] in ("localhost", "127.0.0.1"))


def read_device():
    if request.endpoint == "api_v1.login" or not is_secure():
        return None
    match = re.fullmatch(r"Bearer ([a-f0-9]{32})\.([\w-]{43})", request.headers.get("Authorization", ""),
                         flags=re.ASCII | re.I)
    if not match:
        return None
    selector, secret = match.groups()
    refresh = request.endpoint == "api_v1.refresh"
    query = {"_id": "device:" + selector, "kind": "device", "expires_at": {"$gt": now()},
             "refresh_hash" if refresh else "access_hash": token_key(secret)}
    if not refresh:
        query["access_until"] = {"$gt": now()}
    return registry().account_sessions.find_one(query)


def rotate(initial=None, member=None):
    stamp = now()
    fields = dict(initial or {})
    access, refresh_secret = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    fields.update(access_hash=token_key(access), refresh_hash=token_key(refresh_secret),
                  access_until=stamp + timedelta(seconds=ACCESS_SECONDS),
                  uid=member["_id"] if member else None, auth_version=member.get("auth_version", 0) if member else None)
    sessions = registry().account_sessions
    if initial:
        fields.update(device_id=ObjectId(), issued_at=stamp)
        fields.update(_id="device:" + secrets.token_hex(16), kind="device", expires_at=stamp + timedelta(days=30))
        sessions.insert_one(fields)
        record = fields
    else:
        old = g.account_session
        # Every rotation consumes both credentials, including a PIN unlock or switch.
        record = sessions.find_one_and_update(
            {"_id": old["_id"], "refresh_hash": old["refresh_hash"], "expires_at": {"$gt": stamp}},
            {"$set": fields}, return_document=True)
        if not record:
            abort(401)
    prefix = record["_id"].split(":")[1] + "."
    return jsonify(access_token=prefix + access, refresh_token=prefix + refresh_secret,
                   token_type="Bearer", expires_in=max(0, min(ACCESS_SECONDS, int((record["expires_at"]-stamp).total_seconds()))),
                   expires_at=record["expires_at"].isoformat(), locked=not member)


@bp.post("/devices/login")
def login():
    data = payload("identity", "password", "device_name")
    label = string(data, "device_name", 48, optional=True) or "移动设备"
    account = login_candidate(string(data, "identity", 320))
    if not check_password(account, string(data, "password", 128, strip=False)) or not profile_ready(account):
        abort(401, "账号或密码错误，或账号尚未完成设置。")
    root = registry()
    try:
        member = current_membership(root, account["_id"])
    except ValueError:
        abort(403)
    if not member or member.get("status") != "active" or not root.families.find_one(
            {"_id": member["family_id"], **OPEN_FAMILY}):
        abort(403, "请先在网页端完成家庭设置。")
    return rotate({"device_name": label, "account_id": account["_id"],
                   "account_auth_version": account.get("auth_version", 0),
                   "family_id": member["family_id"], "parent_id": member["user_id"]})


@bp.post("/devices/refresh")
def refresh():
    return rotate(member=g.user)


@bp.post("/devices/unlock")
def unlock():
    data = payload("member_id", "pin")
    uid = oid(string(data, "member_id", 24))
    pin = string(data, "pin", 6)
    db = get_db()
    if not uid:
        abort(422)
    if _rate_limited(db, "pin", str(uid)):
        abort(429)
    member = db.users.find_one(visible_members({"_id": uid}))
    if not member or not valid_pin(pin) or not verify_member_pin(member, pin):
        abort(401, "成员口令无效。")
    return rotate(member=member)


@bp.post("/devices/lock")
def lock():
    return rotate()


@bp.delete("/devices/current")
def revoke():
    old = g.account_session
    registry().account_sessions.delete_one({"_id": old["_id"]})
    return "", 204


@bp.get("/session")
def session_info():
    if not g.account or not g.family_id or not g.account_session:
        abort(401)
    info = dict(locked=not g.user, language=g.locale, timezone=str(g.timezone),
                family_id=str(g.family_id), family_name=g.family_name, actions=[])
    if not g.user:
        info["members"] = [{"id": str(m["_id"]), "name": m["name"], "role": m["role"]}
                           for m in get_db().users.find(visible_members(), {"role": 1, "name": 1})]
    else:
        info["member"] = {"id": str(g.user["_id"]), "name": g.user["name"], "role": g.user["role"]}
        actions = ["dashboard", "ledger", "pet-events"]
        device = g.account_session.get("kind") == "device"
        if g.user["role"] == "parent":
            actions.append("pending")
            if device:
                actions.extend(["adjustments", "claim-decision", "redemption-decision"])
                if g.is_family_parent:
                    actions.append("devices")
            if reports.can_analyze():
                actions.append("analysis")
                if device and g.membership["role"] == "owner":
                    actions.append("exports")
        elif device:
            actions.extend(["steps", "claims", "redemptions"])
        info["actions"] = actions
    return jsonify(info)


def own_devices():
    if not g.user:
        abort(401)
    if not g.is_family_parent or g.user["role"] != "parent":
        abort(403)
    return {"kind": "device", "account_id": g.account["_id"], "family_id": g.family_id,
            "parent_id": g.membership["user_id"], "expires_at": {"$gt": now()},
            "account_auth_version": g.account.get("auth_version", 0)}


@bp.get("/devices")
def devices():
    rows = registry().account_sessions.find(own_devices(), {
        "device_id": 1, "device_name": 1, "issued_at": 1, "expires_at": 1}).sort("issued_at", -1)
    return jsonify(items=[{"id": str(row["device_id"]), "name": row["device_name"],
                           "current": row["_id"] == g.account_session["_id"],
                           "issued_at": row["issued_at"].isoformat(), "expires_at": row["expires_at"].isoformat()}
                          for row in rows if row.get("device_id")])


@bp.delete("/devices/<device_id>")
def revoke_other(device_id):
    query = own_devices()
    target = oid(device_id)
    if not target or not registry().account_sessions.delete_one(dict(query, device_id=target)).deleted_count:
        abort(404)
    return "", 204
