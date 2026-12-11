"""Family checkout, payer orders and WeChat Pay notifications."""

import io
import re
from datetime import datetime, time, timedelta

from flask import Blueprint, Response, abort, flash, g, redirect, render_template, request, url_for

from .. import billing
from ..db import get_db, registry
from ..identities import verified_recently
from ..models import now, oid
from .auth import _rate_limited

bp = Blueprint("billing", __name__)


def _may_view_orders():
    return bool(g.account and (g.is_family_parent or not g.user and verified_recently()))


def _payer_order(order_id):
    if not _may_view_orders() or not re.fullmatch(r"[0-9a-f]{32}", order_id):
        abort(404)
    order = registry().payment_orders.find_one({"_id": order_id, "account_id": g.account["_id"]})
    if not order:
        abort(404)
    return order


@bp.get("/membership")
def membership():
    if not g.account:
        return redirect(url_for("auth.parent_login"))
    if not _may_view_orders():
        return redirect(url_for("public.who"))

    can_buy = (g.is_family_parent and "QuestlyHarmony" not in request.user_agent.string
               and billing.gateway().enabled() and billing.feature_enabled("new_orders"))
    orders = registry().payment_orders.find({"account_id": g.account["_id"]}).sort("created_at", -1).limit(30)
    end = billing.entitlement_end(g.family_id) if g.is_family_parent else None
    return render_template("billing/membership.html", orders=orders, end=end,
                           can_analyze=g.is_family_parent and billing.analysis_allowed(g.family_id, end),
                           prices=billing.effective_prices() if can_buy else [], amount=billing.amount_text)


@bp.post("/membership/orders")
def order_create():
    if not g.is_family_parent or "QuestlyHarmony" in request.user_agent.string:
        abort(403)
    if not billing.gateway().enabled() or not billing.feature_enabled("new_orders"):
        abort(503)
    key = request.form.get("idempotency_key", "")
    if not re.fullmatch(r"[0-9a-f]{32}", key):
        abort(400)
    if _rate_limited(registry(), "purchase", str(g.account["_id"]), limit=15):
        abort(429)
    try:
        order = billing.place_order(g.account["_id"], g.family_id, oid(request.form.get("price_id")), key)
    except ValueError as error:
        flash(str(error), "error")
        return redirect(url_for("billing.membership"))
    return redirect(url_for("billing.order_detail", order_id=order["_id"]))


@bp.get("/membership/orders/<order_id>")
def order_detail(order_id):
    order = _payer_order(order_id)
    return render_template("billing/order.html", order=order, amount=billing.amount_text,
                           refund=registry().refunds.find_one({"order_id": order_id}),
                           can_pay=g.is_family_parent and g.family_id == order["family_id"]
                           and "QuestlyHarmony" not in request.user_agent.string and billing.gateway().enabled())


@bp.post("/membership/orders/<order_id>/qr")
def order_qr(order_id):
    import qrcode
    from qrcode.image.svg import SvgPathImage

    order = _payer_order(order_id)
    if not g.is_family_parent or g.family_id != order["family_id"] or "QuestlyHarmony" in request.user_agent.string:
        abort(403)
    if not billing.gateway().enabled():
        abort(503)
    if _rate_limited(registry(), "purchase-qr", order_id, limit=12):
        abort(429)
    try:
        code = billing.order_qr(order)
        if not code:
            raise ValueError("订单已结束或过期。")
        image = qrcode.make(code, image_factory=SvgPathImage)
    except (OSError, ValueError):
        flash("暂时无法生成付款二维码。请刷新订单状态后重试。", "error")
        return redirect(url_for("billing.order_detail", order_id=order_id))
    buffer = io.BytesIO()
    image.save(buffer)
    return render_template("billing/order.html", order=order, amount=billing.amount_text, can_pay=True,
                           qr=buffer.getvalue().decode("utf-8"), refund=None)


@bp.post("/membership/orders/<order_id>/refresh")
def refresh(order_id):
    order = _payer_order(order_id)
    if not billing.gateway().enabled():
        abort(503)
    if _rate_limited(registry(), "payment-status", order_id, limit=30):
        abort(429)
    try:
        billing.sync_order(order)
        refund = registry().refunds.find_one({"order_id": order_id, "status": "processing"})
        if refund:
            billing.record_refund(order, refund, billing.gateway().query_refund(refund))
    except (OSError, ValueError):
        flash("暂时无法获取交易结果，请稍后再查询。", "error")
    return redirect(url_for("billing.order_detail", order_id=order_id))


@bp.post("/membership/orders/<order_id>/refund")
def refund_request(order_id):
    order = _payer_order(order_id)
    reason = request.form.get("reason", "").strip()
    if not 1 <= len(reason) <= 200:
        abort(400)
    try:
        billing.create_refund(order, reason)
        flash("整单退款申请已提交，处理进度可在订单页查看。", "success")
    except ValueError as error:
        flash(str(error), "error")
    return redirect(url_for("billing.order_detail", order_id=order_id))


@bp.post("/billing/wechat/notify")
def notify():
    if not billing.gateway().enabled():
        abort(404)
    try:
        billing.apply_notification(*billing.gateway().notify(request.headers, request.get_data()))
    except (OSError, ValueError, KeyError):
        abort(400)
    return Response(status=204)


@bp.get("/membership/analysis")
def analysis():
    if not g.is_family_parent or not billing.analysis_allowed(g.family_id, billing.entitlement_end(g.family_id)):
        abort(403)
    db = get_db()
    today = now().astimezone(g.timezone).date()
    start = today - timedelta(days=29)
    period = {"created_at": {"$gte": datetime.combine(start, time.min, tzinfo=g.timezone)}}
    activity = list(db.transactions.aggregate([{"$match": period}, {"$group": {"_id": None, "earned": {"$sum": {
        "$cond": [{"$gt": ["$delta", 0]}, "$delta", 0]}}, "spent": {"$sum": {
        "$cond": [{"$lt": ["$delta", 0]}, {"$abs": "$delta"}, 0]}}}}]))
    quests = db.quest_claims.count_documents({**period, "status": "approved"})
    reviewed = db.quest_claims.count_documents({**period, "status": {"$in": ["approved", "rejected"]}})
    return render_template("billing/analysis.html", totals=activity[0] if activity else {"earned": 0, "spent": 0},
                           start=start.isoformat(), today=today.isoformat(), quests=quests,
                           pass_rate=round(100 * quests / reviewed) if reviewed else None,
                           rewards=db.redemptions.count_documents({**period, "status": "approved"}))
