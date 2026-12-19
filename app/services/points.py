"""The single transactional entry point for every points balance change."""

import uuid
from datetime import datetime, timezone

from bson import ObjectId
from bson.errors import InvalidId
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from ..db import DEFAULT_POINTS_RULES, MAX_MANUAL_DELTA
from .pets import apply_points_effect

EARNED_KINDS = ("quest", "parent_award")
MANUAL_KINDS = ("parent_award", "parent_deduct")


class PointsRuleError(ValueError):
    """A manual adjustment violates a family rule."""


def manual_rules(db, session=None):
    """Never lift the platform cap or allow an overdraft on manual adjustments."""
    doc = db.family_settings.find_one({"_id": "family"}, {"points_rules": 1}, session=session) or {}
    settings = doc.get("points_rules", {})
    if not isinstance(settings, dict):
        return {"max_manual_delta": 0, "min_balance": 0}
    rules = {**DEFAULT_POINTS_RULES, **settings}
    limit, floor = rules["max_manual_delta"], rules["min_balance"]
    if (not isinstance(limit, int) or isinstance(limit, bool)
            or not isinstance(floor, int) or isinstance(floor, bool) or floor > 2**63 - 1 - MAX_MANUAL_DELTA):
        return {"max_manual_delta": 0, "min_balance": 0}
    return {"max_manual_delta": max(0, min(limit, MAX_MANUAL_DELTA)), "min_balance": max(0, floor)}


def _manual_input(delta, reason, kind):
    if (type(delta) is not int or not delta or abs(delta) > MAX_MANUAL_DELTA
            or (delta > 0) != (kind == "parent_award")):
        raise PointsRuleError(f"每次加扣分必须为 1 至 {MAX_MANUAL_DELTA} 的整数。")
    if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 240:
        raise PointsRuleError("请填写 1 至 240 个字符的积分变动原因。")
    return reason.strip()


def adjust_manual_points(db, kid_id, delta, reason, actor, *, idempotency_key):
    kind = "parent_award" if type(delta) is int and delta > 0 else "parent_deduct"
    return adjust_points(db, kid_id, delta, reason, actor, kind, idempotency_key=idempotency_key)


def _oid(value):
    try:
        return value if isinstance(value, ObjectId) else ObjectId(str(value))
    except (InvalidId, TypeError):
        return None


def _now():
    return datetime.now(timezone.utc)


class PointsRequestConflict(ValueError):
    """An existing request number belongs to a different balance change."""


def _entry_details(kid_id, delta, reason, actor, kind, source_type, source_id, reversal_of):
    return {
        "kid_id": kid_id,
        "delta": delta,
        "reason": str(reason or ("积分奖励" if delta > 0 else "积分扣除"))[:240],
        "kind": kind,
        "source_type": source_type,
        "source_id": _oid(source_id),
        "reversal_of": _oid(reversal_of),
        "actor_id": actor.get("_id"),
    }


def _replay(db, prior, details, session=None):
    if any(prior.get(field) != value for field, value in details.items()):
        raise PointsRequestConflict("此请求编号已用于其他积分操作，请刷新后重试。")
    kid = db.users.find_one({"_id": prior["kid_id"]}, session=session)
    return kid, dict(prior, replayed=True)


def adjust_points(db, kid_id, delta, reason, actor, kind="parent_award",
                  *, idempotency_key=None, source_type="manual", source_id=None):
    """Atomically update balance, lifetime points, ledger and linked pet HP.

    Returns ``(updated_kid, transaction)`` or ``(None, None)`` on a rejected
    debit / unknown child. Positive points count toward lifetime earnings only
    for quest and parent award transactions.
    """
    if kind in MANUAL_KINDS:
        reason = _manual_input(delta, reason, kind)
    kid_oid = _oid(kid_id)
    if not kid_oid:
        return None, None
    delta = int(delta)
    if delta == 0:
        return None, None
    key = str(idempotency_key or uuid.uuid4().hex)[:180]
    actor = actor or {}
    details = _entry_details(kid_oid, delta, reason, actor, kind, source_type, source_id, None)
    prior = db.transactions.find_one({"idempotency_key": key})
    if prior:
        return _replay(db, prior, details)

    stamp = _now()
    client = db.client

    def commit(session):
        return apply_points_in_session(
            db, session, kid_oid, delta, reason, actor, kind,
            idempotency_key=key, source_type=source_type,
            source_id=source_id, stamp=stamp)

    try:
        with client.start_session() as session:
            return session.with_transaction(commit)
    except DuplicateKeyError:
        prior = db.transactions.find_one({"idempotency_key": key})
        if not prior:
            raise
        return _replay(db, prior, details)


def apply_points_in_session(db, session, kid_id, delta, reason, actor, kind,
                            *, idempotency_key, source_type, source_id=None,
                            stamp=None, reversal_of=None, notification_note=""):
    """Apply points from a caller-owned Mongo transaction."""
    if kind in MANUAL_KINDS:
        reason = _manual_input(delta, reason, kind)
    kid_oid = _oid(kid_id)
    if not kid_oid or int(delta) == 0:
        return None, None
    key = str(idempotency_key)[:180]
    delta = int(delta)
    actor = actor or {}
    details = _entry_details(kid_oid, delta, reason, actor, kind, source_type, source_id, reversal_of)
    prior = db.transactions.find_one({"idempotency_key": key}, session=session)
    if prior:
        return _replay(db, prior, details, session)
    # Replaying a committed request is safe even after a family lowers its cap.
    floor = 0
    if kind in MANUAL_KINDS:
        rules = manual_rules(db, session)
        limit = rules["max_manual_delta"]
        if not limit:
            raise PointsRuleError("当前家庭已暂停手动加扣分。")
        if abs(delta) > limit:
            raise PointsRuleError(f"当前家庭每次加扣分不能超过 {limit} 积分。")
        floor = rules["min_balance"]
    stamp = stamp or _now()
    inc = {"points": delta}
    if delta > 0 and kind in EARNED_KINDS:
        inc["lifetime_points"] = delta
    query = {"_id": kid_oid, "role": "kid"}
    if source_type == "manual" or kind == "redeem":
        query["status"] = {"$ne": "inactive"}
    if delta < 0:
        query["points"] = {"$gte": floor - delta}
    updated = db.users.find_one_and_update(
        query, {"$inc": inc}, return_document=ReturnDocument.AFTER, session=session)
    if not updated:
        return None, None
    entry = {
        **details,
        "kid_name": updated.get("name", "孩子"),
        "balance_before": int(updated.get("points", 0)) - delta,
        "balance_after": int(updated.get("points", 0)),
        "idempotency_key": key,
        "actor_name": actor.get("name", "Questly"), "created_at": stamp,
        "_id": ObjectId(),
    }
    apply_points_effect(db, updated, entry, session)
    db.transactions.insert_one(entry, session=session)
    events = {"quest": "quest_approved", "parent_award": "points_awarded",
              "parent_deduct": "points_deducted"}
    if kind in events:
        pet_effect = entry.get("pet_effect", {})
        hp_delta = int(pet_effect.get("applied_hp_delta", 0))
        hp_text = (f"宠物生命值{'+' if hp_delta > 0 else ''}{hp_delta}" if hp_delta else "")
        db.notifications.insert_one({
            **({"claim_id": source_id} if kind == "quest" else {}),
            "transaction_id": entry["_id"], "user_id": kid_oid, "event": events[kind], "event_type": events[kind],
            "title": (f"获得 {delta} 积分" if delta > 0 else f"扣除 {abs(delta)} 积分"),
            "body": " · ".join(v for v in (entry["reason"], hp_text, notification_note) if v),
            "read": False, "created_at": stamp,
        }, session=session)
    return updated, entry
