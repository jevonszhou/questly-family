"""Order and refund state, and the family entitlement derived from paid orders."""

from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError

from bson import ObjectId
from flask import current_app
from pymongo.errors import DuplicateKeyError

from . import wechat_pay
from .db import registry
from .families import token_key
from .models import now


def gateway():
    return current_app.config.get("PAYMENT_GATEWAY") or wechat_pay


def feature_enabled(name, default=True):
    policy = registry().feature_policies.find_one({"_id": name})
    return bool(policy.get("enabled", default)) if policy else default


def analysis_allowed(family_id, end):
    root = registry()
    global_policy = root.feature_policies.find_one({"_id": "family_analysis"}) or {}
    family = root.families.find_one({"_id": family_id}, {"analysis_policy": 1}) or {}
    mode = family.get("analysis_policy", "default")
    return (global_policy.get("enabled", True) and mode != "disabled"
            and (mode == "free" or global_policy.get("access") == "free" or bool(end)))


def prices():
    return registry().membership_prices.find({"online": True, "effective_at": {"$lte": now()}}).sort("effective_at", -1)


def effective_prices():
    plans = {}
    for price in prices():
        plans.setdefault(price["plan"], price)
    return [price for price in plans.values() if price.get("active")]


def amount_text(amount):
    return f"¥{amount // 100}.{amount % 100:02d}"


def place_order(account_id, family_id, price_id, idempotency_key):
    root = registry()
    order_id = token_key(f"{account_id}:{family_id}:{idempotency_key}")[:32]
    order = root.payment_orders.find_one({"_id": order_id})
    if order:
        return order
    quote = next((p for p in effective_prices() if p["_id"] == price_id), None)
    if not quote:
        raise ValueError("价格已变更，请刷新后重新购买。")
    created = now()
    order = {"_id": order_id, "account_id": account_id, "family_id": family_id, "price_id": price_id,
             "plan": quote["plan"], "name": quote["name"], "days": quote["days"], "amount": quote["amount"],
             "currency": "CNY", "mchid": gateway().setting("MERCHANT_ID"), "appid": gateway().setting("APP_ID"),
             "created_at": created, "expires_at": created + timedelta(minutes=30), "status": "pending"}
    try:
        root.payment_orders.insert_one(order)
    except DuplicateKeyError:
        order = root.payment_orders.find_one({"_id": order_id})
    return order


def order_qr(order):
    if order["status"] != "pending" or order["expires_at"] <= now():
        return None
    if order.get("code_url"):
        return order["code_url"]
    code_url = gateway().create_order(order)
    registry().payment_orders.update_one({"_id": order["_id"], "status": "pending"}, {"$set": {"code_url": code_url}})
    return code_url


def _record_paid(order, data, transaction=None):
    amount = data.get("amount") or {}
    if (data.get("out_trade_no") != order["_id"] or data.get("mchid") != order["mchid"]
            or data.get("appid") != order["appid"] or amount.get("total") != order["amount"]
            or amount.get("currency") != order["currency"] or not data.get("transaction_id")):
        raise ValueError("Payment does not match the order")
    paid_at = datetime.fromisoformat(data["success_time"])
    if paid_at.tzinfo is None:
        raise ValueError("Invalid payment time")
    if order.get("transaction_id") and order["transaction_id"] != data["transaction_id"]:
        raise ValueError("Different transaction ID for the same order")
    registry().payment_orders.update_one({"_id": order["_id"], "status": {"$ne": "paid"}},
        {"$set": {"status": "paid", "paid_at": paid_at.astimezone(timezone.utc),
                  "transaction_id": data["transaction_id"]}, "$unset": {"code_url": ""}}, session=transaction)


def sync_order(order):
    if order["status"] not in ("pending", "paid"):
        return
    try:
        result = gateway().query_order(order)
    except HTTPError as error:
        if error.code != 404 or order["expires_at"] > now() or order.get("code_url"):
            raise
        result = {"trade_state": "CLOSED"}
    state = result.get("trade_state")
    if order["status"] == "paid" and state not in ("SUCCESS", "REFUND"):
        raise ValueError("Paid order and provider status differ")
    if state in ("SUCCESS", "REFUND"):
        _record_paid(order, result)
    if state == "REFUND" and not registry().refunds.find_one({"order_id": order["_id"]}, {"_id": 1}):
        raise ValueError("Refund at provider has no matching Questly refund")
    if state == "NOTPAY" and order["expires_at"] <= now():
        gateway().close_order(order)
        result = gateway().query_order(order)
        state = result.get("trade_state")
        if state == "SUCCESS":
            _record_paid(order, result)
        elif state != "CLOSED":
            raise ValueError("Provider has not confirmed that the order closed")
    if state == "CLOSED":
        registry().payment_orders.update_one({"_id": order["_id"], "status": "pending"},
                                             {"$set": {"status": "closed"}, "$unset": {"code_url": ""}})


def create_refund(order, reason):
    if order["status"] != "paid" or order.get("refunded_at"):
        raise ValueError("仅已完成支付且未退款的订单可以申请退款。")
    return registry().refunds.find_one_and_update({"_id": order["_id"]}, {"$setOnInsert": {
        "order_id": order["_id"], "created_at": now(), "status": "requested", "reason": reason,
        "amount": order["amount"], "currency": order["currency"],
    }}, upsert=True, return_document=True)


def _apply_refund(order, refund, data, transaction):
    amount = data.get("amount") or {}
    if (data.get("out_trade_no") != order["_id"] or data.get("out_refund_no") != refund["_id"]
            or data.get("transaction_id") != order.get("transaction_id")
            or data.get("mchid", order["mchid"]) != order["mchid"]
            or amount.get("total") != order["amount"] or amount.get("refund") != refund["amount"]
            or amount.get("currency", order["currency"]) != order["currency"]):
        raise ValueError("Refund does not match the order")
    state = {"SUCCESS": "succeeded", "PROCESSING": "processing", "CLOSED": "failed", "ABNORMAL": "failed"}.get(
        data.get("refund_status") or data.get("status"))
    if not state:
        raise ValueError("Unsupported refund state")
    if refund["status"] == "succeeded":
        return
    if refund["status"] == "failed" and state == "processing":
        return
    root = registry()
    root.refunds.update_one({"_id": refund["_id"]}, {"$set": {"status": state, "updated_at": now()}}, session=transaction)
    if state == "succeeded":
        root.payment_orders.update_one({"_id": order["_id"], "refunded_at": {"$exists": False}},
                                       {"$set": {"refunded_at": now()}}, session=transaction)


def record_refund(order, refund, data):
    root = registry()
    with root.client.start_session() as handle:
        handle.with_transaction(lambda txn: _apply_refund(order, root.refunds.find_one(
            {"_id": refund["_id"]}, session=txn), data, txn))


def sync_refund(order, refund):
    channel = gateway()
    try:
        result = channel.query_refund(refund)
    except HTTPError as error:
        if error.code != 404:
            raise
        result = channel.request_refund(order, refund)
    record_refund(order, refund, result)


def apply_notification(event_id, event_type, data):
    if not isinstance(event_id, str) or not 1 <= len(event_id) <= 128 or not isinstance(data, dict):
        raise ValueError("Invalid notification")
    if event_type not in ("TRANSACTION.SUCCESS", "REFUND.SUCCESS", "REFUND.CLOSED", "REFUND.ABNORMAL"):
        return
    root = registry()

    def apply(txn):
        if root.payment_events.find_one({"_id": event_id}, session=txn):
            return
        order = root.payment_orders.find_one({"_id": data.get("out_trade_no")}, session=txn)
        if not order:
            raise ValueError("Unknown order")
        if event_type == "TRANSACTION.SUCCESS" and data.get("trade_state") == "SUCCESS":
            _record_paid(order, data, txn)
        elif event_type.startswith("REFUND."):
            refund = root.refunds.find_one({"_id": data.get("out_refund_no"), "order_id": order["_id"]}, session=txn)
            if not refund:
                raise ValueError("Unknown refund")
            _apply_refund(order, refund, data, txn)
        else:
            raise ValueError("Invalid payment status")
        root.payment_events.insert_one({"_id": event_id, "kind": event_type, "order_id": order["_id"],
                                        "created_at": now()}, session=txn)

    try:
        with root.client.start_session() as handle:
            handle.with_transaction(apply)
    except DuplicateKeyError:
        if not root.payment_events.find_one({"_id": event_id}):
            raise


def review_transaction(kind, reference, reason=None):
    issues = registry().payment_review
    key = f"{kind}:{reference}"
    if reason:
        issues.update_one({"_id": key}, {"$set": {
            "kind": kind, "reference": reference, "reason": reason, "updated_at": now(),
        }}, upsert=True)
    else:
        issues.delete_one({"_id": key})


def entitlement_end(family_id):
    return entitlement_ends(registry(), [family_id]).get(family_id)


def entitlement_ends(root, family_ids):
    current = now()
    scope = {"family_id": {"$in": family_ids}}
    ends = {}
    for order in root.payment_orders.find({**scope, "status": "paid", "refunded_at": {"$exists": False}},
                                           {"family_id": 1, "paid_at": 1, "days": 1}).sort(
                                               [("family_id", 1), ("paid_at", 1), ("_id", 1)]):
        family_id = order["family_id"]
        end = ends.get(family_id)
        start = max(end, order["paid_at"]) if end else order["paid_at"]
        ends[family_id] = start + timedelta(days=order["days"])
    for grant in root.family_entitlements.find({**scope, "expires_at": {"$gt": current},
                                                "revoked_at": {"$exists": False}},
                                               {"family_id": 1, "expires_at": 1}):
        family_id, expires = grant["family_id"], grant["expires_at"]
        ends[family_id] = max(ends.get(family_id, expires), expires)
    return {family_id: end for family_id, end in ends.items() if end > current}
