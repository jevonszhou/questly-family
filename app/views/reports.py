"""Family history and audited exports. Keep database documents behind an allowlist."""
import csv
from datetime import date, datetime, time, timedelta
from io import StringIO

from werkzeug.exceptions import BadRequest, RequestEntityTooLarge

from flask import Blueprint, Response, abort, g, jsonify, render_template, request, url_for

from .. import billing
from ..db import get_db
from ..models import now, oid
from .helpers import parent_required

bp = Blueprint("reports", __name__)
PAGE = 30
EXPORT_LIMIT = 5000
REPORTS = {
    "ledger": ("积分流水", "transactions", {
        "kind": "类型", "reason": "原因", "balance_before": "变动前余额", "delta": "积分变动",
        "balance_after": "变动后余额", "actor_name": "操作人", "source_id": "关联单号",
        "reversal_of": "原扣款编号"}),
    "tasks": ("任务审核", "quest_claims", {
        "quest_title": "任务名称", "period": "周期", "points": "申请分值", "status": "状态",
        "submit_note": "完成说明", "review_note": "审核意见", "decided_by": "审核人",
        "decided_at": "处理时间", "transaction_id": "入账流水编号"}),
    "orders": ("奖励订单", "redemptions", {
        "reward_title": "奖励名称", "cost": "兑换积分", "status": "状态",
        "decided_by": "处理人", "decided_at": "处理时间", "debit_transaction_id": "扣款编号",
        "refund_transaction_id": "退款编号"}),
    "pets": ("宠物事件", "pet_events", {
        "reason": "原因", "hp_before": "原生命值", "applied_hp_delta": "实际变化",
        "hp_after": "新生命值", "actor_name": "操作人", "transaction_id": "积分流水编号"}),
}
KINDS = {"parent_award": "家长奖励", "parent_deduct": "家长扣分", "quest": "任务奖励",
         "redeem": "奖励兑换", "refund": "兑换退款", "award": "奖励", "deduct": "扣分"}
STATES = {"tasks": {"pending": "待审核", "approved": "已通过", "rejected": "已退回"},
          "orders": {"pending": "待交付", "approved": "已交付", "rejected": "已退款"}}


@bp.errorhandler(BadRequest)
@bp.errorhandler(RequestEntityTooLarge)
def invalid_report(error):
    message = "请检查筛选条件和日期范围。" if error.code == 400 else "记录过多，请缩小日期范围后重试。"
    if request.endpoint == "reports.ledger":
        return jsonify(error=message), error.code
    return Response(message, status=error.code, mimetype="text/plain")


def may_export():
    return (g.is_family_parent and g.membership["role"] == "owner"
            and billing.analysis_allowed(g.family_id, billing.entitlement_end(g.family_id)))


def _bounds(params):
    limits = {}
    try:
        for name, op, offset in (("start", "$gte", 0), ("end", "$lt", 1)):
            if params.get(name):
                day = date.fromisoformat(params[name]) + timedelta(days=offset)
                limits[op] = datetime.combine(day, time.min, g.timezone)
    except (ValueError, OverflowError):
        abort(400)
    if len(limits) == 2 and limits["$gte"] >= limits["$lt"]:
        abort(400)
    return limits


def _cursor(query, cursor):
    try:
        stamp, record = cursor.split("|", 1)
        dt = datetime.fromisoformat(stamp)
        if not dt.tzinfo or not oid(record):
            abort(400)
    except ValueError:
        abort(400)
    query["$or"] = [{"created_at": {"$lt": dt}}, {"created_at": dt, "_id": {"$lt": oid(record)}}]


def _read(params, *, export=False, child_id=None):
    db = get_db()
    tab = params.get("tab", "ledger")
    if tab not in REPORTS:
        abort(404)
    title, collection, detail = REPORTS[tab]
    columns = {"created_at": "记录时间", "kid_name": "孩子", **detail,
               "kid_id": "孩子编号", "_id": "记录编号"}
    query = {}
    kids = [] if child_id else list(db.users.find({"role": "kid"}, {"name": 1, "status": 1}).sort("name", 1))
    names = {k["_id"]: k["name"] for k in kids}
    if child_id:
        query["kid_id"] = child_id
        names[child_id] = g.user["name"]
    elif params.get("kid_id"):
        target = oid(params["kid_id"])
        if target not in names:
            abort(404)
        query["kid_id"] = target
    if dates := _bounds(params):
        query["created_at"] = dates
    options = KINDS if tab == "ledger" else STATES.get(tab, {})
    if status := params.get("filter"):
        if status not in options:
            abort(400)
        query["kind" if tab == "ledger" else "status"] = status
    if not export and params.get("cursor"):
        _cursor(query, params["cursor"])
    size = EXPORT_LIMIT if export else PAGE
    records = list(db[collection].find(query, {k: 1 for k in columns})
                   .sort([("created_at", -1), ("_id", -1)]).limit(size + 1))
    if export and len(records) > size:
        abort(413, description="记录超过 5000 条，请缩小日期范围。")
    cursor = None
    if len(records) > size:
        records.pop()
        last = records[-1]
        cursor = last["created_at"].isoformat() + "|" + str(last["_id"])
    rows = []
    for doc in records:
        name = doc.get("kid_name") or names.get(doc["kid_id"], "已停用成员")
        row = {}
        for key in columns:
            value = doc.get(key)
            if key == "kid_name":
                value = name
            elif key == "kind":
                value = KINDS.get(value, "其他调整")
            elif key == "status":
                value = STATES[tab].get(value, "未知")
            elif key in ("_id", "kid_id") or key.endswith("_id") or key == "reversal_of":
                value = str(value) if value else ""
            elif key == "period" and value == "once":
                value = "一次"
            elif isinstance(value, datetime):
                value = value.astimezone(g.timezone).isoformat(timespec="seconds")
            row[key] = value if value is not None else ""
        rows.append(row)
    return dict(title=title, tab=tab, columns=columns, rows=rows, cursor=cursor,
                options=options, kids=kids)


@bp.get("/parent/history")
@parent_required
def history():
    data = _read(request.args)
    fields = {k: request.args.get(k, "") for k in ("kid_id", "start", "end", "filter")}
    following = url_for("reports.history", tab=data["tab"], cursor=data["cursor"],
                        **fields) if data["cursor"] else None
    return render_template("parent/history.html", **data, fields=fields, following=following,
                           tabs=REPORTS, can_export=may_export(), timezone=g.timezone)


def csv_cell(value):
    if isinstance(value, str) and (value.startswith(("\t", "\r", "\n")) or
                                   value.lstrip().startswith(("=", "+", "-", "@"))):
        return "'" + value
    return value


@bp.post("/parent/history/export")
@parent_required
def export_history():
    if not may_export():
        abort(403)
    fmt = request.form.get("format")
    if fmt not in ("csv", "json"):
        abort(400)
    data = _read(request.form, export=True)
    rows, columns = data["rows"], data["columns"]
    get_db().audit_logs.insert_one({
        "action": "history.export", "actor_id": g.user["_id"], "actor_role": "parent",
        "target_type": data["tab"], "target_id": request.form.get("kid_id") or "all",
        "start": request.form.get("start"), "end": request.form.get("end"),
        "filter": request.form.get("filter"), "count": len(rows), "format": fmt, "created_at": now()})
    if fmt == "json":
        result = jsonify([{label: row[k] for k, label in columns.items()} for row in rows])
    else:
        stream = StringIO(newline="")
        writer = csv.writer(stream)
        writer.writerow(columns.values())
        writer.writerows([csv_cell(row[k]) for k in columns] for row in rows)
        result = Response("\ufeff" + stream.getvalue(), content_type="text/csv; charset=utf-8")
    result.headers["Content-Disposition"] = f'attachment; filename="questly-{data["tab"]}.{fmt}"'
    return result


@bp.get("/api/v1/ledger")
def ledger():
    if not g.user:
        return jsonify(error="请先解锁家庭成员"), 401
    if g.user["role"] not in ("kid", "parent"):
        return jsonify(error="无权查看积分"), 403
    own = g.user["_id"] if g.user["role"] == "kid" else None
    if own and request.args.get("kid_id", str(own)) != str(own):
        return jsonify(error="只能查看自己的积分"), 403
    params = {**request.args.to_dict(), "tab": "ledger"}
    data = _read(params, child_id=own)
    return jsonify(items=data["rows"], next_cursor=data["cursor"], timezone=str(g.timezone))
