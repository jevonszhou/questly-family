"""Family history and audited exports. Keep database documents behind an allowlist."""
import csv
import hmac
import json
import secrets
from datetime import date, datetime, time, timedelta
from hashlib import sha256
from io import StringIO

from werkzeug.exceptions import BadRequest, RequestEntityTooLarge

from flask import Blueprint, Response, abort, g, jsonify, render_template, request, url_for

from .. import billing
from ..db import get_db
from ..models import now, oid
from .helpers import kid_required, parent_required

bp = Blueprint("reports", __name__)
PAGE = 30
EXPORT_LIMIT = 5000
REPORTS = {
    "ledger": ("积分流水", "transactions", {
        "kind": "类型", "reason": "原因", "balance_before": "变动前余额", "delta": "积分变动",
        "balance_after": "变动后余额", "actor_name": "操作人", "source_id": "关联单号",
        "reversal_of": "原扣款编号", "hp_change": "实际生命值变化"}),
    "tasks": ("任务审核", "quest_claims", {
        "quest_title": "任务名称", "period": "周期", "seq": "周期内序号", "points": "申请分值", "status": "状态",
        "submit_note": "完成说明", "review_note": "审核意见", "decided_by": "审核人",
        "decided_at": "处理时间", "transaction_id": "入账流水编号"}),
    "orders": ("奖励订单", "redemptions", {
        "reward_title": "奖励名称", "cost": "兑换积分", "status": "状态",
        "decided_by": "处理人", "decided_at": "处理时间", "debit_transaction_id": "扣款编号",
        "refund_transaction_id": "退款编号", "stock_mode_at_purchase": "原库存方式",
        "stock_period": "原库存周期"}),
    "pets": ("宠物事件", "pet_events", {
        "pet_name": "宠物", "pet_id": "宠物编号", "event_type": "事件",
        "requested_hp_delta": "理论变化", "reason": "原因", "hp_before": "原生命值", "applied_hp_delta": "实际变化",
        "hp_after": "新生命值", "actor_name": "操作人", "transaction_id": "积分流水编号"}),
}
EXTRA = {
    "accounts": ("孩子账户", "users", {
        "status": "状态", "points": "可用积分", "lifetime_points": "累计获得", "pet_name": "当前宠物"}),
    "audit": ("操作审计", "audit_logs", {
        "actor_name": "操作人", "action": "操作", "target_type": "对象", "target_id": "对象编号",
        "result": "结果", "start": "起始日", "end": "截止日", "filter": "筛选条件",
        "record": "筛选记录编号", "transaction": "筛选流水编号",
        "count": "导出条数", "format": "导出格式", "privacy": "脱敏方式", "fields": "导出字段"}),
}
ACTIONS = {"kid.created": "创建孩子", "kid.updated": "更新孩子", "kid.deactivated": "停用孩子",
           "kid.restored": "恢复孩子", "kid.pin.updated": "重置成员口令", "pet.adopted": "领养宠物",
           "pet.hp.adjusted": "调整生命值", "pet_rules.updated": "修改生命值规则",
           "family_settings.updated": "修改家庭设置", "history.export": "导出数据"}
OBJECTS = {"user": "家庭成员", "pet": "宠物", "family_settings": "家庭设置",
           **{k: v[0] for k, v in {**REPORTS, **EXTRA}.items()}}
EVENTS = {"manual_adjustment": "手动调整", "points_linked": "积分联动", "max_hp_changed": "修改上限"}
KINDS = {"initial": "初始积分", "parent_award": "家长奖励", "parent_deduct": "家长扣分", "quest": "任务奖励",
         "redeem": "奖励兑换", "refund": "兑换退款", "award": "奖励", "deduct": "扣分"}
STATES = {"accounts": {"active": "正常", "inactive": "已停用"},
          "tasks": {"pending": "待审核", "approved": "已通过", "rejected": "已退回"},
          "orders": {"pending": "待交付", "approved": "已交付", "rejected": "已退款"}}


@bp.errorhandler(BadRequest)
@bp.errorhandler(RequestEntityTooLarge)
def invalid_report(error):
    message = "请检查筛选条件和日期范围。" if error.code == 400 else "记录过多，请缩小日期范围后重试。"
    if error.description == "请至少选择一列。":
        message = error.description
    if request.endpoint == "reports.ledger":
        return jsonify(error=message), error.code
    return Response(message, status=error.code, mimetype="text/plain")


def can_analyze():
    return g.is_family_parent and billing.analysis_allowed(g.family_id, billing.entitlement_end(g.family_id))


def may_export():
    return g.is_family_parent and g.membership["role"] == "owner" and can_analyze()


def _bounds(params):
    limits = {}
    try:
        for name, op, offset in (("start", "$gte", 0), ("end", "$lt", 1)):
            if params.get(name):
                day = date.fromisoformat(params[name]) + timedelta(days=offset)
                if not 2 <= day.year <= 9998:
                    abort(400)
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
        if not dt.tzinfo or not 2 <= dt.year <= 9998 or not oid(record):
            abort(400)
    except (OverflowError, ValueError):
        abort(400)
    query["$or"] = [{"created_at": {"$lt": dt}}, {"created_at": dt, "_id": {"$lt": oid(record)}}]


def _columns(all_fields, params):
    selected = params.getlist("cols") if hasattr(params, "getlist") else []
    if params.get("choose") and not selected:
        abort(400, description="请至少选择一列。")
    if set(selected) - set(all_fields):
        abort(400)
    return {k: label for k, label in all_fields.items() if not selected or k in selected}


def _related(db, tab, records):
    if tab == "pets":
        ids = {r.get("pet_id") for r in records}
        return {r["_id"]: r["name"] for r in db.pets.find({"_id": {"$in": list(ids)}}, {"name": 1})}
    if tab == "accounts":
        ids = [r["_id"] for r in records]
        return {r["kid_id"]: r["name"] for r in db.pets.find(
            {"kid_id": {"$in": ids}, "is_active": True}, {"kid_id": 1, "name": 1})}
    if tab == "audit":
        ids = {r.get("actor_id") for r in records}
        return {r["_id"]: r["name"] for r in db.users.find({"_id": {"$in": list(ids)}}, {"name": 1})}
    return {}


def _display(doc, tab, names, related, columns):
    key_id = doc.get("kid_id") if tab != "accounts" else doc["_id"]
    values = dict(doc, kid_id=key_id, kid_name=doc.get("kid_name") or names.get(key_id, "已停用成员"))
    if tab == "accounts":
        values.update(kid_name=doc["name"], pet_name=related.get(key_id, "未领养"),
                      status=doc.get("status", "active"))
    elif tab == "ledger":
        effect = doc.get("pet_effect") or {}
        values["hp_change"] = effect.get("applied_hp_delta") if effect.get("applied") else None
        values["kind"] = ("初始积分" if doc.get("source_type") == "initial"
                          else KINDS.get(doc.get("kind"), "其他调整"))
    elif tab == "tasks":
        values["seq"] = (doc.get("seq") or 0) + 1
        if doc.get("period") == "once":
            values["period"] = "一次"
    elif tab == "orders":
        values["stock_period"] = (doc.get("stock_reservation") or {}).get("period")
        values["stock_mode_at_purchase"] = {"fixed": "固定库存", "unlimited": "不限量",
            "periodic": "周期限量"}.get(doc.get("stock_mode_at_purchase"), "未记录")
    elif tab == "pets":
        values["pet_name"] = related.get(doc.get("pet_id"), "历史宠物")
        values["event_type"] = EVENTS.get(doc.get("event_type"), "其他变动")
    elif tab == "audit":
        target = doc.get("target_id")
        options = {**KINDS, **EVENTS, **ACTIONS, **STATES.get(doc.get("target_type"), {})}
        values.update(actor_name=related.get(doc.get("actor_id"), "系统或历史成员"),
                      action=ACTIONS.get(doc.get("action"), "其他操作"),
                      target_type=OBJECTS.get(doc.get("target_type"), "其他对象"),
                      target_id={"all": "全部", "family": "本家庭"}.get(str(target), target),
                      result="已完成" if doc.get("action") in ACTIONS else "已记录",
                      filter=options.get(doc.get("filter"), "全部"))
    if tab in STATES:
        values["status"] = STATES[tab].get(values.get("status"), "未知")
    row = {}
    for key in columns:
        value = values.get(key)
        if key == "_id" or key.endswith("_id") or key == "reversal_of":
            value = str(value) if value else ""
        elif isinstance(value, datetime):
            value = value.astimezone(g.timezone).isoformat(timespec="seconds")
        row[key] = value if isinstance(value, (int, str, float)) else ""
    return row


def _read(params, *, export=False, child_id=None, extended=False):
    db = get_db()
    tab = params.get("tab", "ledger")
    tables = {**REPORTS, **EXTRA} if extended else REPORTS
    if tab not in tables:
        abort(404)
    if tab == "audit" and (not g.is_family_parent or g.membership["role"] != "owner"):
        abort(403)
    title, collection, detail = tables[tab]
    fields = {"created_at": "记录时间", "kid_name": "孩子", **detail,
              "kid_id": "孩子编号", "_id": "记录编号"}
    if tab == "audit":
        fields = {"created_at": "记录时间", **detail, "_id": "记录编号"}
    elif tab == "accounts":
        fields.pop("_id")
    columns = _columns(fields, params)
    query = {"role": "kid"} if tab == "accounts" else {}
    kids = [] if child_id or tab == "audit" else list(db.users.find(
        {"role": "kid"}, {"name": 1, "status": 1}).sort("name", 1))
    names = {k["_id"]: k["name"] for k in kids}
    if child_id:
        if params.get("kid_id") and params["kid_id"] != str(child_id):
            abort(403)
        query["kid_id"] = child_id
        names[child_id] = g.user["name"]
    elif params.get("kid_id"):
        target = oid(params["kid_id"])
        if target not in names:
            abort(404)
        query["_id" if tab == "accounts" else "kid_id"] = target
    if dates := _bounds(params):
        query["created_at"] = dates
    option_key, options = {"ledger": ("kind", KINDS), "audit": ("action", ACTIONS),
                           "pets": ("event_type", EVENTS)}.get(tab, ("status", STATES.get(tab, {})))
    if status := params.get("filter"):
        if status not in options:
            abort(400)
        if tab == "ledger" and status == "initial":
            query["source_type"] = "initial"
        elif tab == "ledger" and status == "parent_award":
            query.update(kind="parent_award", source_type={"$ne": "initial"})
        elif tab == "accounts" and status == "active":
            query[option_key] = {"$ne": "inactive"}
        else:
            query[option_key] = status
    if params.get("record"):
        if tab not in REPORTS or not oid(params["record"]):
            abort(400)
        query["_id"] = oid(params["record"])
    if params.get("transaction"):
        if tab != "pets" or not oid(params["transaction"]):
            abort(400)
        query["transaction_id"] = oid(params["transaction"])
    if not export and params.get("cursor"):
        _cursor(query, params["cursor"])
    size = EXPORT_LIMIT if export else PAGE
    extra = {"accounts": ["name"], "orders": ["stock_reservation.period"],
             "audit": ["actor_id"], "ledger": ["pet_effect.applied", "pet_effect.applied_hp_delta",
                                                "source_type"]}.get(tab, [])
    projection = {k: 1 for k in [*fields, *extra, "_id"]}
    records = list(db[collection].find(query, projection)
                   .sort([("created_at", -1), ("_id", -1)]).limit(size + 1))
    if export and len(records) > size:
        abort(413)
    cursor = None
    if len(records) > size:
        records.pop()
        last = records[-1]
        cursor = last["created_at"].isoformat() + "|" + str(last["_id"])
    related = _related(db, tab, records)
    rows = [_display(doc, tab, names, related, fields) for doc in records]
    return dict(title=title, tab=tab, columns=columns, available=fields, rows=rows, cursor=cursor,
                options=options, kids=kids)


def _page(*, child=False, extended=False):
    analysis = not child and can_analyze()
    if extended and not analysis:
        abort(403)
    owner = analysis and g.membership["role"] == "owner"
    data = _read(request.args, child_id=g.user["_id"] if child else None, extended=extended)
    fields = {k: request.args.get(k, "") for k in ("kid_id", "start", "end", "filter", "record", "transaction")}
    if child:
        fields["kid_id"] = ""
    endpoint = request.endpoint
    state = dict(tab=data["tab"], cols=list(data["columns"]), **fields)
    following = url_for(endpoint, cursor=data["cursor"], **state) if data["cursor"] else None
    tabs = dict(REPORTS)
    if extended:
        tabs.update(EXTRA)
        if not owner:
            tabs.pop("audit")
    preview = [{label: row[k] for k, label in data["columns"].items()} for row in data["rows"]]
    return render_template("parent/history.html", **data, fields=fields, following=following,
                           first=url_for(endpoint, **state), endpoint=endpoint, tabs=tabs,
                           extended=extended, child_view=child, kid=g.user if child else None,
                           analysis=analysis, can_export=owner,
                           structured=json.dumps(preview, ensure_ascii=False, indent=2) if extended else "",
                           timezone=g.timezone)


@bp.get("/parent/history")
@parent_required
def history():
    return _page()


@bp.get("/parent/data")
@parent_required
def data_view():
    return _page(extended=True)


@bp.get("/me/history")
@kid_required
def my_history():
    return _page(child=True)


def _masked(rows, columns):
    salt = secrets.token_bytes(32)
    for row in rows:
        for key in columns:
            if row[key] == "":
                continue
            if key.endswith("_id") or key in {"_id", "reversal_of", "record", "transaction"}:
                row[key] = hmac.new(salt, str(row[key]).encode(), sha256).hexdigest()[:16]
            elif key in {"kid_name", "pet_name", "actor_name", "decided_by", "submit_note",
                         "review_note", "quest_title", "reward_title", "reason"}:
                row[key] = "已隐藏"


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
    privacy = request.form.get("privacy", "masked")
    if privacy not in ("masked", "full"):
        abort(400)
    data = _read(request.form, export=True, extended=True)
    rows, columns = data["rows"], data["columns"]
    if privacy == "masked":
        _masked(rows, columns)
    get_db().audit_logs.insert_one({
        "privacy": "脱敏" if privacy == "masked" else "完整", "fields": "、".join(columns.values()),
        "record": request.form.get("record"), "transaction": request.form.get("transaction"),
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
    return jsonify(items=data["rows"], fields=data["available"], next_cursor=data["cursor"], timezone=str(g.timezone))
