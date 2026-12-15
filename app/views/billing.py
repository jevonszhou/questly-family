"""Family checkout, payer orders and WeChat Pay notifications."""

import csv
import io
import json
import re
from datetime import datetime, time, timedelta
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile
from urllib.parse import quote

from flask import Blueprint, Response, abort, current_app, flash, g, redirect, render_template, request, send_file, url_for

from .. import billing
from ..db import get_db, registry
from ..identities import verified_recently
from ..models import now, oid
from ..services.family_data import TABLES, table_count, table_rows
from ..services.ledger import family_totals
from ..services.pets import DEFAULT_PET_RULES
from ..version import __version__
from .auth import _rate_limited
from .helpers import harmony_client
from .partial import render_navigation_page, vary_navigation

bp = Blueprint("billing", __name__)
bp.after_request(vary_navigation)


def _web_checkout():
    return g.is_family_parent and not harmony_client()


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

    can_buy = (_web_checkout()
               and billing.gateway().enabled() and billing.feature_enabled("new_orders"))
    orders = registry().payment_orders.find({"account_id": g.account["_id"]}).sort("created_at", -1).limit(30)
    end = billing.entitlement_end(g.family_id) if g.is_family_parent else None
    return render_template("billing/membership.html", orders=orders, end=end,
                           can_analyze=g.is_family_parent and billing.analysis_allowed(g.family_id, end),
                           prices=billing.effective_prices() if can_buy else [], amount=billing.amount_text)


@bp.post("/membership/orders")
def order_create():
    if not _web_checkout():
        abort(403)
    if not billing.gateway().enabled() or not billing.feature_enabled("new_orders"):
        abort(503)
    key = request.form.get("idempotency_key", "")
    if (set(request.form) - {"_csrf", "price_id", "idempotency_key"}
            or any(len(request.form.getlist(field)) != 1 for field in ("price_id", "idempotency_key"))
            or not re.fullmatch(r"[0-9a-f]{32}", key)):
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
                           channel_ready=billing.gateway().enabled(), expiry=billing.order_expiry(order),
                           expired=billing.order_expiry(order) <= now(),
                           can_pay=_web_checkout() and g.family_id == order["family_id"]
                           and billing.gateway().enabled())


@bp.post("/membership/orders/<order_id>/qr")
def order_qr(order_id):
    import qrcode
    from qrcode.image.svg import SvgPathImage

    order = _payer_order(order_id)
    if not _web_checkout() or g.family_id != order["family_id"]:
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
        flash("暂未取得付款码，请先刷新订单状态。若仍待支付且无法取码，可取消后重新购买。", "error")
        return redirect(url_for("billing.order_detail", order_id=order_id))
    buffer = io.BytesIO()
    image.save(buffer)
    return render_template("billing/order.html", order=order, amount=billing.amount_text, can_pay=True,
                           qr=buffer.getvalue().decode("utf-8"), channel_ready=True, refund=None)


@bp.post("/membership/orders/<order_id>/cancel")
def order_cancel(order_id):
    order = _payer_order(order_id)
    if order["status"] == "pending":
        if not billing.gateway().enabled() and order.get("qr_requested", True):
            abort(503)
        if _rate_limited(registry(), "payment-cancel", order_id, limit=6):
            abort(429)
        try:
            billing.sync_order(order, cancel=True)
        except (OSError, ValueError, KeyError):
            billing.review_transaction("order", order_id, "取消订单时渠道结果未确认。")
            flash("取消结果待确认，请稍后刷新订单状态，暂勿重复购买。", "error")
    return redirect(url_for("billing.order_detail", order_id=order_id))


@bp.post("/membership/orders/<order_id>/refresh")
def refresh(order_id):
    order = _payer_order(order_id)
    if not billing.gateway().enabled():
        abort(503)
    if _rate_limited(registry(), "payment-status", order_id, limit=30):
        abort(429)
    refund = None
    try:
        billing.sync_order(order)
        refund = registry().refunds.find_one({"order_id": order_id, "status": "processing"})
        if refund:
            billing.sync_refund(order, refund, retry_missing=False)
    except (OSError, ValueError, KeyError):
        billing.review_transaction("refund" if refund else "order", refund["_id"] if refund else order_id,
                                   "用户查单时渠道结果未确认。")
        flash("暂时无法获取交易结果，请稍后再查询。", "error")
    return redirect(url_for("billing.order_detail", order_id=order_id))


@bp.post("/membership/orders/<order_id>/refund")
def refund_request(order_id):
    order = _payer_order(order_id)
    reason = request.form.get("reason", "").strip()
    if (set(request.form) - {"_csrf", "reason"} or len(request.form.getlist("reason")) != 1
            or not 1 <= len(reason) <= 200):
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
        current_app.logger.warning("WeChat Pay notification rejected. Check channel logs and reconciliation.")
        abort(400)
    return Response(status=204)


def _require_analysis():
    if not billing.family_data_allowed():
        abort(403)


@bp.get("/membership/data")
def data_view():
    _require_analysis()
    key = request.args.get("table", "children")
    if key not in TABLES:
        abort(404)
    db = get_db()
    indexes = _selected_columns(key)
    fields = TABLES[key][1]
    page_size = 100
    count = table_count(db, key)
    pages = max(1, (count + page_size - 1) // page_size)
    page = min(pages, max(1, request.args.get("page", 1, type=int)))
    return render_navigation_page(
        "billing/data.html", tables=TABLES, selected=key, count=count, page=page, pages=pages,
        columns=[fields[i] for i in indexes], indexes=indexes, column_args=_column_args(indexes, fields),
        rows=[_select_cells(row, indexes) for row in
              table_rows(db, key, g.timezone, offset=(page - 1) * page_size, limit=page_size)],
    )


def _selected_columns(key):
    available = range(len(TABLES[key][1]))
    selected = set(request.args.getlist("column"))
    return [i for i in available if str(i) in selected] or list(available)


def _column_args(indexes, fields):
    return {"column": indexes} if len(indexes) != len(fields) else {}


def _select_cells(row, indexes):
    return [row[i] for i in indexes]


def _download(chunks, mimetype, name, fallback, *, scope, fields=None):
    db = get_db()
    audit_id = db.audit_logs.insert_one({
        "actor_id": g.user["_id"], "actor_role": g.user["role"],
        "action": "family_data.exported", "target_type": "family_export",
        "account_id": g.account["_id"], "family_id": g.family_id,
        "membership_role": g.membership["role"], "source": "api" if request.blueprint == "api_v1" else "web",
        "target_id": scope, "format": mimetype, "columns": fields,
        "created_at": now(), "status": "started", "row_count": 0,
    }).inserted_id

    def track():
        rows = 0
        status = "interrupted"
        try:
            for chunk, new_rows in chunks:
                rows += new_rows
                yield chunk
            status = "completed"
        finally:
            db.audit_logs.update_one({"_id": audit_id}, {"$set": {
                "status": status, "row_count": rows, "finished_at": now(),
            }})

    response = Response(track(), mimetype=mimetype)
    response.headers["Content-Disposition"] = (
        f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(name)}"
    )
    response.cache_control.no_store = True
    return response


def _csv_cell(value):
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


@bp.get("/membership/data/export/<key>.csv")
def export_table(key):
    _require_analysis()
    if key not in TABLES:
        abort(404)
    title, fields = TABLES[key]
    indexes = _selected_columns(key)
    columns = _select_cells(fields, indexes)
    db, tz = get_db(), g.timezone

    def chunks():
        yield "\ufeff", 0
        with db.client.start_session(snapshot=True) as session, io.StringIO(newline="") as buffer:
            writer = csv.writer(buffer)
            writer.writerow(columns)
            yield buffer.getvalue(), 0
            for row in table_rows(db, key, tz, session=session):
                buffer.seek(0)
                buffer.truncate()
                writer.writerow(map(_csv_cell, _select_cells(row, indexes)))
                yield buffer.getvalue(), 1

    return _download(chunks(), "text/csv", f"{title}.csv", f"{key}.csv", scope=key, fields=columns)


@bp.get("/membership/data/export/family.json")
def export_family_data():
    _require_analysis()
    db, tz = get_db(), g.timezone
    family_name = g.family_name

    def chunks():
        with db.client.start_session(snapshot=True) as session:
            settings = db.family_settings.find_one(
                {"_id": "family"}, {"pet_rules": 1, "family_name": 1}, session=session,
            ) or {}
            rules = {**DEFAULT_PET_RULES, **(settings.get("pet_rules") or {})}
            numerator = int(rules["ratio_numerator"]) if rules["enabled"] else 0
            denominator = max(1, int(rules["ratio_denominator"]))
            ratio = numerator // denominator if numerator % denominator == 0 else numerator / denominator
            metadata = {"家庭": settings.get("family_name") or family_name, "每积分生命值": ratio, "数据版本": 1}
            yield json.dumps(metadata, ensure_ascii=False)[:-1], 0
            for key, (title, columns) in TABLES.items():
                yield ",\n" + json.dumps(title, ensure_ascii=False) + ": [", 0
                separator = "\n"
                for row in table_rows(db, key, tz, session=session):
                    yield separator + json.dumps(dict(zip(columns, row, strict=True)), ensure_ascii=False), 1
                    separator = ",\n"
                yield "]", 0
            yield "\n}\n", 0

    return _download(chunks(), "application/json", "家庭积分.json", "family-points.json", scope="family")


@bp.get("/membership/data/self-hosting")
def self_hosting():
    _require_analysis()
    return render_template("billing/self_hosting.html", version=__version__)


@bp.get("/membership/data/api-spec")
def api_spec():
    _require_analysis()
    return send_file(Path(current_app.root_path) / "api-v1.zh-CN.md",
                     mimetype="text/markdown", as_attachment=True, download_name="Questly-API-v1.md")


@bp.get("/membership/data/release.zip")
def self_hosted_release():
    _require_analysis()
    root = Path(current_app.root_path).parent
    package = io.BytesIO()
    runtime_files = (
        ".dockerignore", ".env.example", "Dockerfile", "docker-compose.yml", "requirements.txt",
        "wsgi.py", "LICENSE", "scripts/init-replica-set.js", "app/api-v1.zh-CN.md",
    )
    with ZipFile(package, "w", ZIP_DEFLATED) as archive:
        for name in runtime_files:
            archive.write(root / name, name)
        for directory, suffixes in (
            ("app", {".py"}), ("app/templates", {".html"}),
            ("app/static", {".css", ".js", ".png", ".svg", ".webmanifest"}),
        ):
            for path in (root / directory).rglob("*"):
                if path.suffix in suffixes and path.is_file() and not path.is_symlink():
                    if path.resolve().is_relative_to((root / directory).resolve()):
                        archive.write(path, path.relative_to(root).as_posix())
        archive.writestr("README.md", render_template("billing/self_hosting_readme.md", version=__version__))
    package.seek(0)
    return send_file(package, mimetype="application/zip", as_attachment=True,
                     download_name=f"questly-web-{__version__}.zip")


@bp.get("/membership/analysis")
def analysis():
    _require_analysis()
    return render_template("billing/analysis.html", **analysis_data(get_db(), g.timezone))


def analysis_data(db, timezone):
    today = now().astimezone(timezone).date()
    start = today - timedelta(days=29)
    bounds = {
        "$gte": datetime.combine(start, time.min, tzinfo=timezone),
        "$lt": datetime.combine(today + timedelta(days=1), time.min, tzinfo=timezone),
    }
    settled = {"decided_at": bounds}
    quests = db.quest_claims.count_documents({**settled, "status": "approved"})
    reviewed = db.quest_claims.count_documents({**settled, "status": {"$in": ["approved", "rejected"]}})
    return dict(
        totals=family_totals(db, {"created_at": bounds}),
        start=start.isoformat(), today=today.isoformat(), quests=quests,
        pass_rate=round(100 * quests / reviewed) if reviewed else None,
        rewards=db.redemptions.count_documents({**settled, "status": "approved"}),
    )
