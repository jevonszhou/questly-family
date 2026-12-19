"""Per-member inbox, reconciliation and wallet reads."""
from flask import abort, g, jsonify, request

from ...billing import current_analysis_allowed
from ...db import get_db
from ...models import oid
from ...notify import mark_read, news_page, unread_count
from ...services.points import manual_rules
from ...services.redemptions import display_redemptions
from ..helpers import _news_targets, local_now
from ..kid import _news_copy
from ..parent import _parent_news_copy
from ..preview import _trend
from . import before_id, bp, child_for, key, limit, payload, require_role, view


@bp.get("/notifications")
def notifications():
    if set(request.args) - {"before", "limit"}:
        abort(422)
    db, uid = get_db(), g.user["_id"]
    page = news_page(db, uid, cursor=oid(before_id()), limit=limit())
    if page is None:
        abort(404)
    rows, _, more = page
    for row in rows:
        row.pop("target", None)
    _news_targets(db, rows)
    translate = _news_copy if g.user["role"] == "kid" else _parent_news_copy
    ids = [oid(row["transaction_id"]) for row in rows if row.get("transaction_id")]
    transactions = {row["_id"]: row for row in db.transactions.find(
        {"_id": {"$in": ids}, "kid_id": uid}, {"_id": 1})} if ids else {}
    items = []
    for row in rows:
        target = row.get("target")
        kind = None
        if target:
            kind = "redemption" if row["is_order"] else "claim"
        elif row.get("claim_id") or row.get("redemption_id"):
            # Do not disclose snapshots of a missing or inaccessible target.
            row = dict(row, title="", body="")
        elif row.get("transaction_id"):
            target = transactions.get(oid(row["transaction_id"]))
            if target:
                kind = "transaction"
            else:
                row = dict(row, title="", body="")
        items.append(dict(view.fields(translate(row), "title", "body", "created_at", "read", "event"),
                          id=str(row["_id"]), target_type=kind, target_id=str(target["_id"]) if target else None))
    return jsonify(items=items, unread=unread_count(db, uid), next_cursor=str(rows[-1]["_id"]) if more else None)


@bp.post("/notifications/<notice_id>/read")
def read_notification(notice_id):
    if payload():
        abort(422)
    db, uid = get_db(), g.user["_id"]
    row = db.notifications.find_one({"_id": oid(notice_id), "user_id": uid})
    if not row:
        abort(404)
    mark_read(db, uid, [row])
    return jsonify(id=notice_id, read=True, unread=unread_count(db, uid))


@bp.get("/me/records/<kind>/<item_id>")
def my_record(kind, item_id):
    require_role("kid")
    db = get_db()
    tables = {"claim": db.quest_claims, "redemption": db.redemptions, "transaction": db.transactions}
    if kind not in tables:
        abort(404)
    row = tables[kind].find_one({"_id": oid(item_id), "kid_id": g.user["_id"]})
    if not row:
        abort(404)
    if kind == "claim":
        return jsonify(claim=view.claim(row))
    if kind == "transaction":
        return jsonify(entry=view.ledger(row))
    return jsonify(redemption=view.redemption(display_redemptions(db, [row])[0]))


@bp.get("/operations/<kind>")
def operation_status(kind):
    # Keep the request key out of URLs, access logs and the response.
    db = get_db()
    uid = g.user["_id"]
    query = {"idempotency_key": key()}
    if kind == "adjustment":
        require_role("parent")
        table = db.transactions
        query.update(actor_id=uid, source_type="manual", kid_id=child_for(db)["_id"])
    elif kind in ("claim", "redemption"):
        require_role("kid")
        query.update(kid_id=uid)
        if kind == "claim":
            table = db.quest_claims
            query.update(submitted_by_parent_id=None)
        else:
            table = db.redemptions
            query.update(requested_by_id=uid)
    else:
        abort(404)
    item = table.find_one(query, {"_id": 1})
    # A concurrent transaction can still commit. Only reuse the exact original key and payload.
    return jsonify(record_id=str(item["_id"]) if item else None, recorded=bool(item))


@bp.get("/wallet")
def wallet():
    db = get_db()
    child = child_for(db)
    period = request.args.get("days", "7")
    if period not in ("7", "30"):
        abort(422)
    chart = _trend(db, child["_id"], local_now(), int(period))
    trend = None
    if current_analysis_allowed():
        trend = [view.fields(day, "day", "credit", "debit") for day in chart["points"]]
    return jsonify(child=view.member(child), net=chart["net"], trend=trend,
                   rules=manual_rules(db) if g.user["role"] == "parent" else None)
