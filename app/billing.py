"""Order and refund state, and the family entitlement derived from paid orders."""

from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError

from bson import ObjectId
from flask import current_app, g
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


def current_analysis_allowed():
    if "family_analysis_allowed" not in g:
        family_id = g.family_id
        g.family_analysis_allowed = bool(family_id and analysis_allowed(family_id, entitlement_end(family_id)))
    return g.family_analysis_allowed


def family_data_allowed():
    """Export and family-wide analysis require the signed-in parent's own binding.

    load_access verifies active membership and the unlocked profile on every request.
    Owners and invited parents have the same rights. A managed PIN alone is insufficient.
    """
    return bool(g.is_family_parent and g.user and g.user["role"] == "parent"
                and not g.user.get("managed_parent") and current_analysis_allowed())


PRICE_ORDER = [("effective_at", -1), ("_id", -1)]


def current_prices(at):
    """Last published version per plan, including the versions that delist it."""
    plans = {}
    for price in registry().membership_prices.find({"online": True, "effective_at": {"$lte": at}}).sort(PRICE_ORDER):
        plans.setdefault(price["plan"], price)
    return plans


def effective_prices():
    return [price for price in current_prices(now()).values() if price.get("active")]


def price_history(limit=30):
    at = now()
    current = current_prices(at)
    for price in registry().membership_prices.find({}).sort(PRICE_ORDER).limit(limit):
        if not price.get("online"):
            status = "未发布"
        elif price["effective_at"] > at:
            status = "待上架" if price.get("active") else "待下架"
        elif current.get(price["plan"], {}).get("_id") != price["_id"]:
            status = "已替代"
        else:
            status = "上架" if price.get("active") else "下架"
        yield {**price, "status": status}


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
             "created_at": created, "expires_at": created + timedelta(minutes=30), "status": "pending",
             "qr_requested": False}
    try:
        root.payment_orders.insert_one(order)
    except DuplicateKeyError:
        order = root.payment_orders.find_one({"_id": order_id})
    return order


def order_expiry(order):
    return order.get("expires_at") or order["created_at"] + timedelta(minutes=30)


def order_qr(order):
    """Claim issuance before I/O. Never issue a second QR for an uncertain payment."""
    orders = registry().payment_orders
    at = now()
    if not order.get("expires_at"):
        orders.update_one({"_id": order["_id"], "status": "pending", "expires_at": {"$exists": False}},
                          {"$set": {"expires_at": order_expiry(order)}})
    scope = {"_id": order["_id"], "status": "pending", "expires_at": {"$gt": at},
             "cancel_requested_at": {"$exists": False}}
    current = orders.find_one(scope)
    if not current or current.get("code_url"):
        return current and current.get("code_url")
    if current.get("qr_requested", True):
        if _issuing(current):
            return None
        sync_order(current)
    at = now()
    claim = {**scope, "expires_at": {"$gt": at}, "qr_requested": False, "code_url": {"$exists": False}}
    if not orders.update_one(claim, {"$set": {"qr_requested": True, "qr_started_at": at}}).modified_count:
        return None
    code = gateway().create_order(current)
    if not isinstance(code, str) or not code.startswith("weixin://wxpay/") or len(code) > 1024:
        raise ValueError("Invalid payment QR code")
    saved = orders.update_one({**scope, "expires_at": {"$gt": now()}, "qr_started_at": at},
                              {"$set": {"code_url": code}, "$unset": {"qr_started_at": ""}})
    return code if saved.modified_count else None


def _issuing(order):
    return order.get("qr_started_at") and order["qr_started_at"] > now() - timedelta(seconds=30)


def _record_paid(order, data, transaction=None):
    amount = data.get("amount")
    txid = data.get("transaction_id")
    if (not isinstance(amount, dict) or type(amount.get("total")) is not int
            or data.get("out_trade_no") != order["_id"] or data.get("mchid") != order["mchid"]
            or data.get("appid") != order["appid"] or amount["total"] != order["amount"]
            or amount.get("currency") != order["currency"] or not isinstance(txid, str) or not txid
            or not isinstance(data.get("success_time"), str)):
        raise ValueError("Payment does not match the order")
    paid_at = datetime.fromisoformat(data["success_time"])
    if paid_at.tzinfo is None:
        raise ValueError("Invalid payment time")
    orders = registry().payment_orders
    try:
        updated = orders.update_one({"_id": order["_id"], "status": "pending"},
            {"$set": {"status": "paid", "paid_at": paid_at.astimezone(timezone.utc), "transaction_id": txid},
             "$unset": {"code_url": "", "qr_started_at": "", "cancel_requested_at": ""}}, session=transaction)
    except DuplicateKeyError as error:
        raise ValueError("Payment already recorded against another order") from error
    if not updated.matched_count and not orders.find_one(
            {"_id": order["_id"], "status": "paid", "transaction_id": txid}, session=transaction):
        raise ValueError("Payment conflicts with the existing order")


def _query_order(order):
    result = gateway().query_order(order)
    if not isinstance(result, dict):
        raise ValueError("Invalid order response")
    for key, field in (("out_trade_no", "_id"), ("mchid", "mchid"), ("appid", "appid")):
        if key in result and result[key] != order.get(field):
            raise ValueError("Order reference mismatch")
    if "amount" in result:
        amount = result["amount"]
        if (not isinstance(amount, dict) or type(amount.get("total")) is not int
                or amount["total"] != order["amount"] or amount.get("currency", "CNY") != order["currency"]):
            raise ValueError("Order amount mismatch")
    return result


def sync_order(order, *, cancel=False):
    root = registry()
    orders = root.payment_orders
    pending = {"_id": order["_id"], "status": "pending"}
    if cancel:
        orders.update_one(pending, {"$set": {"cancel_requested_at": now()}})
    order = orders.find_one({"_id": order["_id"]})
    if not order or order["status"] == "closed" or (cancel and order["status"] == "paid"):
        return
    closing = order["status"] == "pending" and (order.get("cancel_requested_at") or order_expiry(order) <= now())
    # Only new, explicitly unissued orders can be closed locally. This also races
    # safely with the first QR claim. Old rows without this marker require a query.
    if order.get("qr_requested") is False and order["status"] == "pending":
        if closing:
            orders.update_one({**pending, "qr_requested": False}, {"$set": {"status": "closed"}})
        return
    if _issuing(order):
        return
    try:
        result = _query_order(order)
    except HTTPError as error:
        if error.code != 404 or order["status"] != "pending" or order.get("code_url"):
            raise
        if not closing:
            orders.update_one({**pending, "qr_started_at": order.get("qr_started_at"),
                               "code_url": {"$exists": False}},
                              {"$set": {"qr_requested": False}, "$unset": {"qr_started_at": ""}})
            return
        result = {"trade_state": "CLOSED"}
    state = result.get("trade_state")
    if order["status"] == "paid" and state not in ("SUCCESS", "REFUND"):
        raise ValueError("Paid order and provider status differ")
    if state == "NOTPAY" and closing:
        try:
            gateway().close_order(order)
        except OSError:
            # A timeout or provider error can also mean payment won the race.
            pass
        result = _query_order(order)
        state = result.get("trade_state")
        if state not in ("SUCCESS", "CLOSED", "REFUND"):
            raise ValueError("Provider has not confirmed that the order closed")
    if state in ("SUCCESS", "REFUND"):
        if state == "REFUND" and not root.refunds.find_one(
                {"order_id": order["_id"], "status": {"$in": ["processing", "succeeded"]}}):
            raise ValueError("Unexpected refund at provider")
        _record_paid(order, result)
    elif state == "CLOSED":
        orders.update_one(pending, {"$set": {"status": "closed"}, "$unset": {"code_url": "", "qr_started_at": ""}})
    elif state not in ("NOTPAY", "USERPAYING"):
        raise ValueError("Unknown payment state")


def create_refund(order, reason):
    if order["status"] != "paid" or order.get("refunded_at"):
        raise ValueError("仅已完成支付且未退款的订单可以申请退款。")
    return registry().refunds.find_one_and_update({"_id": order["_id"]}, {"$setOnInsert": {
        "order_id": order["_id"], "created_at": now(), "status": "requested", "reason": reason,
        "amount": order["amount"], "currency": order["currency"],
    }}, upsert=True, return_document=True)


def _apply_refund(order, refund, data, transaction):
    amount = data.get("amount") if isinstance(data, dict) else None
    if (not order or not refund or order["status"] != "paid" or refund["order_id"] != order["_id"]
            or not isinstance(amount, dict) or type(amount.get("total")) is not int or type(amount.get("refund")) is not int
            or refund["amount"] != order["amount"] or not order.get("transaction_id")
            or data.get("out_trade_no") != order["_id"] or data.get("out_refund_no") != refund["_id"]
            or data.get("transaction_id") != order.get("transaction_id")
            or data.get("mchid", order["mchid"]) != order["mchid"]
            or amount.get("total") != order["amount"] or amount.get("refund") != refund["amount"]
            or amount.get("currency", order["currency"]) != order["currency"]):
        raise ValueError("Refund does not match the order")
    status = data.get("refund_status") or data.get("status")
    if not isinstance(status, str) or data.get("status", status) != status:
        raise ValueError("Inconsistent refund state")
    state = {"SUCCESS": "succeeded", "PROCESSING": "processing", "CLOSED": "failed", "ABNORMAL": "failed"}.get(status)
    if not state:
        raise ValueError("Unsupported refund state")
    if refund["status"] == "succeeded":
        return
    if refund["status"] == "failed" and state == "processing":
        return
    root = registry()
    root.refunds.update_one({"_id": refund["_id"]}, {"$set": {
        "status": state, "provider_status": status, "updated_at": now()}}, session=transaction)
    if state == "failed":
        review_transaction("refund", refund["_id"], "渠道退款异常，请核对原退款单。" if status == "ABNORMAL"
                           else "渠道已关闭退款，请核对原退款单。", transaction=transaction)
    if state == "succeeded":
        review_transaction("refund", refund["_id"], transaction=transaction)
        root.payment_orders.update_one({"_id": order["_id"], "refunded_at": {"$exists": False}},
                                       {"$set": {"refunded_at": now()}}, session=transaction)


def record_refund(order, refund, data):
    root = registry()
    with root.client.start_session() as handle:
        handle.with_transaction(lambda txn: _apply_refund(order, root.refunds.find_one(
            {"_id": refund["_id"]}, session=txn), data, txn))


def sync_refund(order, refund, *, retry_missing=True):
    channel = gateway()
    try:
        result = channel.query_refund(refund)
    except HTTPError as error:
        if error.code != 404 or not retry_missing:
            raise
        # Only a previously approved refund may be retried, always with the original reference.
        current = registry().refunds.find_one({"_id": refund["_id"], "order_id": order["_id"],
                                               "status": "processing", "amount": order["amount"]})
        if not current or order["status"] != "paid" or order.get("refunded_at"):
            raise ValueError("Refund is not eligible for retry") from error
        result = channel.request_refund(order, current)
    record_refund(order, refund, result)
    return registry().refunds.find_one({"_id": refund["_id"]})["status"]


def apply_notification(event_id, event_type, data):
    if not isinstance(event_id, str) or not 1 <= len(event_id) <= 128 or not isinstance(data, dict):
        raise ValueError("Invalid notification")
    if event_type not in ("TRANSACTION.SUCCESS", "REFUND.SUCCESS", "REFUND.CLOSED", "REFUND.ABNORMAL"):
        return
    root = registry()
    reference = data.get("out_trade_no")
    if not isinstance(reference, str) or not reference:
        raise ValueError("Missing payment reference")
    is_refund = event_type.startswith("REFUND.")
    if is_refund and not isinstance(data.get("out_refund_no"), str):
        raise ValueError("Missing refund reference")
    event = {"_id": event_id, "kind": event_type, "order_id": reference}

    def apply(txn):
        existing = root.payment_events.find_one({"_id": event_id}, session=txn)
        if existing and any(existing.get(k) != v for k, v in event.items()):
            raise ValueError("Conflicting event reference")
        if existing:
            return
        order = root.payment_orders.find_one({"_id": reference}, session=txn)
        if not order:
            raise ValueError("Unknown order")
        if event_type == "TRANSACTION.SUCCESS" and data.get("trade_state") == "SUCCESS":
            _record_paid(order, data, txn)
        elif is_refund and data.get("refund_status") == event_type.split(".")[1]:
            refund = root.refunds.find_one({"_id": data.get("out_refund_no"), "order_id": order["_id"]}, session=txn)
            if not refund:
                raise ValueError("Unknown refund")
            _apply_refund(order, refund, data, txn)
        else:
            raise ValueError("Invalid payment status")
        root.payment_events.insert_one({**event, "created_at": now()}, session=txn)

    try:
        with root.client.start_session() as handle:
            handle.with_transaction(apply)
    except (DuplicateKeyError, ValueError) as error:
        if isinstance(error, DuplicateKeyError) and root.payment_events.find_one(event):
            return
        if root.payment_orders.find_one({"_id": reference}, {"_id": 1}):
            refund = root.refunds.find_one({"order_id": reference}) if is_refund else None
            review_transaction("refund" if refund else "order", refund["_id"] if refund else reference,
                               "渠道通知与交易记录不一致，请核对。")
        raise ValueError("Conflicting payment notification") from error


def review_transaction(kind, reference, reason=None, *, transaction=None):
    issues = registry().payment_review
    key = f"{kind}:{reference}"
    if reason:
        issues.update_one({"_id": key}, {"$set": {
            "kind": kind, "reference": reference, "reason": reason, "updated_at": now(),
        }}, upsert=True, session=transaction)
    else:
        issues.delete_one({"_id": key}, session=transaction)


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
