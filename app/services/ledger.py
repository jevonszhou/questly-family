"""Read and reconcile family point records without changing the ledger."""

import re

from ..models import oid
from .points import EARNED_KINDS


KINDS = {
    "opening_balance": "期初积分",
    "quest": "任务奖励",
    "parent_award": "家长加分",
    "parent_deduct": "家长扣分",
    "redeem": "奖励兑换",
    "refund": "兑换退款",
}
OTHER = "其他变动"


APPLICATION_STATES = {"pending": "待审核", "approved": "已通过", "rejected": "已驳回"}
PET_EVENTS = {"points_linked": "积分联动", "manual_adjustment": "手动调整", "max_hp_changed": "生命值上限调整"}


class CursorNotFound(ValueError):
    """No anchor in this child and filter scope."""


def records_for(db, kid_id, *, kind="", search="", before=None, timeframe=None, source=None, limit=30,
                strict_cursor=False):
    """Seek through one child's ledger using the timestamp and ID of the last row."""
    query = {"kid_id": kid_id}
    if timeframe:
        query["created_at"] = timeframe
    if source is not None:
        claim = db.quest_claims.find_one({"_id": source, "kid_id": kid_id}, {"transaction_id": 1}) or {}
        order = db.redemptions.find_one({"_id": source, "kid_id": kid_id},
                                        {"debit_transaction_id": 1, "refund_transaction_id": 1}) or {}
        linked = [entry for entry in (claim.get("transaction_id"), order.get("debit_transaction_id"),
                                       order.get("refund_transaction_id")) if entry is not None]
        query["$or"] = [{"source_id": source}, {"_id": {"$in": linked}}]
    if kind in KINDS:
        query["kind"] = kind
    elif kind == "other":
        query["kind"] = {"$nin": list(KINDS)}
    return _page_records(db.transactions, query, "reason", search, before, limit, strict_cursor)


def related_records_for(db, kid_id, view, *, category="", search="", before=None, timeframe=None,
                        transaction=None, limit=30, strict_cursor=False):
    query = {"kid_id": kid_id}
    if timeframe:
        query["created_at"] = timeframe

    if view == "pets":
        if category in PET_EVENTS:
            query["event_type"] = category
        if transaction is not None:
            query["transaction_id"] = transaction
        collection, title = db.pet_events, "reason"
    else:
        if category in APPLICATION_STATES:
            query["status"] = category
        if view == "redemptions":
            collection, title = db.redemptions, "reward_title"
        else:
            collection, title = db.quest_claims, "quest_title"
    return _page_records(collection, query, title, search, before, limit, strict_cursor)


def _page_records(collection, query, title, search, before, limit, strict_cursor):
    if search:
        query[title] = {"$regex": re.escape(search[:120]), "$options": "i"}
    cursor = oid(before) if before else None
    if cursor:
        anchor = collection.find_one({**query, "_id": cursor}, {"created_at": 1})
        if strict_cursor and not (anchor and anchor.get("created_at")):
            raise CursorNotFound()
        if anchor and anchor.get("created_at"):
            seek = {"$or": [
                {"created_at": {"$lt": anchor["created_at"]}},
                {"created_at": anchor["created_at"], "_id": {"$lt": cursor}},
            ]}
            query = {"$and": [query, seek]}
    rows = list(collection.find(query).sort([("created_at", -1), ("_id", -1)]).limit(limit + 1))
    return {
        "rows": rows[:limit],
        "next_cursor": str(rows[limit - 1]["_id"]) if len(rows) > limit else None,
    }


def family_totals(db, timeframe):
    """Keep refunds separate from earned points, including mixed legacy records."""
    grouped = db.transactions.aggregate([
        {"$match": timeframe},
        {"$group": {
            "_id": "$kind",
            "positive": {"$sum": {"$cond": [{"$gt": ["$delta", 0]}, "$delta", 0]}},
            "negative": {"$sum": {"$cond": [{"$lt": ["$delta", 0]}, {"$abs": "$delta"}, 0]}},
        }},
    ])
    buckets = {kind: [0, 0] for kind in (*KINDS, "other")}
    for group in grouped:
        kind = group["_id"] if group["_id"] in KINDS else "other"
        buckets[kind][0] += group["positive"]
        buckets[kind][1] += group["negative"]

    earned = sum(buckets[kind][0] for kind in EARNED_KINDS)
    opening = buckets["opening_balance"][0]
    refunds = buckets["refund"][0]
    other_credits = sum(values[0] for kind, values in buckets.items()
                        if kind not in (*EARNED_KINDS, "refund", "opening_balance"))
    spent = sum(values[1] for values in buckets.values())
    breakdown = [(title, *buckets[kind]) for kind, title in KINDS.items()]
    breakdown.append((OTHER, *buckets["other"]))
    return {"earned": earned, "refunded": refunds, "spent": spent,
            "opening": opening, "other_credits": other_credits,
            "net": opening + earned + refunds + other_credits - spent,
            "breakdown": breakdown}
