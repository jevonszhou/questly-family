"""Atomic reward redemption and refund operations."""

from datetime import datetime, timezone
import uuid

from bson import ObjectId
from bson.errors import InvalidId
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from ..models import stock_bucket, stock_mode, stock_used
from .points import apply_points_in_session


class _RejectedRedemption(Exception):
    pass


def _oid(value):
    try:
        return value if isinstance(value, ObjectId) else ObjectId(str(value))
    except (InvalidId, TypeError):
        return None


def redeem(db, kid, reward, local_now=None, idempotency_key=None, *, quoted_cost=None, actor=None):
    """Reserve stock, debit points and create both records in one transaction."""
    key = str(idempotency_key or uuid.uuid4().hex)
    if len(f"redeem:{key}") > 180:
        return None, "兑换表单已过期，请刷新后重试。"
    reward_id = _oid(reward.get("_id"))
    kid_id = _oid(kid.get("_id"))
    if not reward_id or not kid_id:
        return None, "这个奖励当前不可兑换。"

    try:
        expected_cost = int(reward["cost"] if quoted_cost is None else quoted_cost)
    except (KeyError, TypeError, ValueError):
        return None, "兑换价格无效，请刷新后重试。"

    actor = actor or kid

    def replay(prior):
        if (prior["reward_id"] != reward_id or prior["kid_id"] != kid_id
                or prior.get("requested_by_id", kid_id) != actor["_id"]
                or (quoted_cost is not None and expected_cost != prior["cost"])):
            return None, "兑换记录不匹配，请刷新后重试。"
        return dict(prior, replayed=True), None

    prior = db.redemptions.find_one({"idempotency_key": key})
    if prior:
        return replay(prior)
    stamp = datetime.now(timezone.utc)
    local_now = local_now or stamp
    client = db.client

    def commit(session):
        prior_redemption = db.redemptions.find_one({"idempotency_key": key}, session=session)
        if prior_redemption:
            return replay(prior_redemption)
        # Lock the reward in the transaction so concurrent checkouts and
        # edits cannot use different prices or limits from the same snapshot.
        current_reward = db.rewards.find_one_and_update(
            {"_id": reward_id, "active": True}, {"$inc": {"stock_revision": 1}}, session=session)
        if not current_reward:
            return None, "这个奖励当前不可兑换。"
        cost = int(current_reward["cost"])
        if cost != expected_cost or cost <= 0:
            raise _RejectedRedemption("兑换价格已变化，请刷新后重新确认。")
        mode = stock_mode(current_reward)
        generation = current_reward.get("stock_generation", 0)
        reservation = None
        if mode == "fixed":
            if int(current_reward.get("stock") or 0) < 1:
                raise _RejectedRedemption("奖励库存不足。")
            db.rewards.update_one({"_id": reward_id}, {"$inc": {"stock": -1}}, session=session)
        elif mode == "periodic":
            reservation = stock_bucket(current_reward, kid, local_now)
            used = stock_used(db, current_reward, kid, local_now, session=session)
            if used >= int(current_reward.get("stock_limit") or 0):
                raise _RejectedRedemption("本周期的奖励数量已用完。")
            db.stock_usage.update_one(
                reservation,
                {"$set": {"used": used + 1}, "$setOnInsert": {"created_at": stamp}},
                upsert=True, session=session,
            )

        updated, transaction = apply_points_in_session(
            db, session, kid_id, -cost, f"兑换奖励：{current_reward['title']}",
            actor, "redeem",
            idempotency_key=f"redeem:{key}", source_type="redemption",
            source_id=None, stamp=stamp)
        if not updated:
            # Raising aborts stock reservations as well as any partial writes.
            raise _RejectedRedemption("积分不足，暂时还不能兑换。")
        doc = {
            "kid_id": kid_id, "kid_name": kid.get("name", "孩子"),
            "requested_by_id": actor["_id"], "requested_by": actor.get("name"),
            "kid_avatar": kid.get("avatar"), "reward_id": reward_id,
            "reward_title": current_reward["title"],
            "reward_emoji": current_reward.get("emoji", "🎁"), "cost": cost,
            "status": "pending", "debit_transaction_id": transaction["_id"],
            "refund_transaction_id": None, "idempotency_key": key,
            "stock_reservation": reservation,
            "stock_snapshot": {"mode": mode, "generation": generation},
            "created_at": stamp, "decided_at": None, "decided_by": None,
            "decided_by_id": None,
        }
        doc["_id"] = db.redemptions.insert_one(doc, session=session).inserted_id
        transaction["source_id"] = doc["_id"]
        db.transactions.update_one({"_id": transaction["_id"]},
                                   {"$set": {"source_id": doc["_id"]}}, session=session)
        return doc, None

    try:
        with client.start_session() as session:
            return session.with_transaction(commit)
    except _RejectedRedemption as exc:
        return None, str(exc)
    except DuplicateKeyError:
        prior = db.redemptions.find_one({"idempotency_key": key})
        return replay(prior) if prior else (None, "兑换没有完成，请重试。")


def _release_stock(db, order, session):
    if reservation := order.get("stock_reservation"):
        updated = db.stock_usage.update_one(
            {**reservation, "used": {"$gt": 0}}, {"$inc": {"used": -1}}, session=session)
        return "released" if updated.modified_count else "reservation_unavailable"

    snapshot = order.get("stock_snapshot") or {}
    mode = snapshot.get("mode")
    if not mode:
        return "legacy_unknown"
    if mode != "fixed":
        return "not_reserved"
    reward = db.rewards.find_one({"_id": order["reward_id"]}, session=session)
    if (not reward or stock_mode(reward) != "fixed"
            or reward.get("stock_generation", 0) != snapshot.get("generation", 0)):
        return "configuration_changed"

    db.rewards.update_one(
        {"_id": reward["_id"]}, {"$inc": {"stock": 1, "stock_revision": 1}}, session=session)
    return "released"


class RefundUnavailable(ValueError):
    """A refund could not be confirmed. Abort all changes to the order."""


def _original_cost(order, debit):
    # Historical orders may predate the link to their debit. Never use the live catalog price.
    if debit and debit["kid_id"] == order["kid_id"] and debit["kind"] == "redeem" and debit["delta"] < 0:
        return -int(debit["delta"])
    return int(order["cost"])


def display_redemptions(db, orders):
    """Resolve the displayed debit and settled refund in one lookup for this page."""
    orders = list(orders)
    ids = {row[field] for row in orders for field in ("debit_transaction_id", "refund_transaction_id")
           if row.get(field)}
    entries = {tx["_id"]: tx for tx in db.transactions.find(
        {"_id": {"$in": list(ids)}, "kind": {"$in": ["redeem", "refund"]}},
        {"kid_id": 1, "kind": 1, "delta": 1},
    )} if ids else {}
    results = []
    for order in orders:
        charged = _original_cost(order, entries.get(order.get("debit_transaction_id")))
        returned = None
        if order["status"] == "rejected":
            refund = entries.get(order.get("refund_transaction_id"))
            if (refund and refund["kid_id"] == order["kid_id"] and refund["kind"] == "refund"
                    and refund["delta"] > 0):
                returned = refund["delta"]
            elif order.get("refund_amount", 0) and order["refund_amount"] > 0:
                returned = order["refund_amount"]
        results.append(dict(order, charged_points=charged, returned_points=returned))
    return results


def decide_redemption(db, redemption_id, approve, actor, *, quoted_refund=None):
    """Deliver or reject an order; the refund and restock cannot split."""
    red_id = _oid(redemption_id)
    if not red_id:
        return None
    stamp = datetime.now(timezone.utc)
    actor = actor or {}
    client = db.client

    def commit(session):
        red = db.redemptions.find_one_and_update(
            {"_id": red_id, "status": "pending"},
            {"$set": {
                "status": "approved" if approve else "rejected",
                "decided_at": stamp, "decided_by": actor.get("name"),
                "decided_by_id": actor.get("_id"),
            }}, return_document=ReturnDocument.AFTER, session=session)
        if not red:
            return None
        if not approve:
            debit = db.transactions.find_one(
                {"_id": red.get("debit_transaction_id"), "kid_id": red["kid_id"],
                 "kind": "redeem", "delta": {"$lt": 0}}, session=session)
            refund_cost = _original_cost(red, debit)
            if quoted_refund is not None and quoted_refund != refund_cost:
                raise RefundUnavailable("退款金额与原扣款不一致，未执行退款。请刷新后重新确认。")
            updated, refund = apply_points_in_session(
                db, session, red["kid_id"], refund_cost,
                f"兑换退款：{red['reward_title']}", actor, "refund",
                idempotency_key=f"redemption-refund:{red['_id']}",
                source_type="redemption", source_id=red["_id"], stamp=stamp,
                reversal_of=red.get("debit_transaction_id"))
            if not updated:
                raise RefundUnavailable("找不到孩子账户，未执行退款。")
            update = {"refund_transaction_id": refund["_id"], "refund_amount": refund_cost,
                      "stock_release": _release_stock(db, red, session)}
            red.update(update)
            db.redemptions.update_one({"_id": red_id}, {"$set": update}, session=session)
        db.notifications.insert_one({
            "user_id": red["kid_id"],
            "event": "purchase_approved" if approve else "purchase_rejected",
            "event_type": "purchase_approved" if approve else "purchase_rejected",
            "title": (f"{red.get('reward_emoji', '🎁')} {red['reward_title']} 已交付" if approve
                      else f"{red['reward_title']} 未获批准"),
            "body": ("家长已确认交付奖励。" if approve
                     else f"{refund_cost} 积分已退回。"),
            "read": False, "created_at": stamp,
        }, session=session)
        return red

    with client.start_session() as session:
        return session.with_transaction(commit)
