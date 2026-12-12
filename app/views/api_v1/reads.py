from flask import abort, g, jsonify, request

from ...db import get_db
from ...models import list_kids
from ...queries.mobile import dashboard
from .. import reports
from ..billing import analysis_data
from ..helpers import local_now
from . import bp
from .common import require_member


@bp.get("/dashboard")
def overview():
    require_member()
    db = get_db()
    parent = g.user["role"] == "parent"
    kids = list_kids(db) if parent else [g.user]
    target = request.args.get("kid_id")
    if not parent and target and target != str(g.user["_id"]):
        abort(403)
    selected = next((k for k in kids if not target or str(k["_id"]) == target), None)
    if target and not selected:
        abort(404)
    result = dashboard(db, selected, local_now(), parent and reports.can_analyze()) if selected else {"kid_id": None}
    return jsonify(**result, kids=[{"id": str(k["_id"]), "name": k["name"]} for k in kids],
                   timezone=str(g.timezone))


@bp.get("/parent/pending")
def pending():
    require_member("parent")
    kind = request.args.get("kind", "claims")
    tab = {"claims": "tasks", "redemptions": "orders"}.get(kind)
    if not tab:
        abort(422)
    params = {k: request.args.get(k) for k in ("kid_id", "cursor")}
    data = reports._read(dict(params, tab=tab, filter="pending"))
    return jsonify(kind=kind, items=data["rows"], fields=data["available"], next_cursor=data["cursor"])


@bp.get("/parent/analysis")
def analysis():
    require_member("parent")
    if not reports.can_analyze():
        abort(403)
    try:
        data, selected, start, end, _ = analysis_data()
    except ValueError:
        abort(422, "请选择不晚于今天、跨度不超过 366 天的有效日期。")
    data.pop("kids")
    for row in data["balances"]["rows"]:
        row["kid_id"] = str(row["kid_id"])
    return jsonify(**data, kid_id=str(selected) if selected else None, start=start.isoformat(),
                   end=end.isoformat(), timezone=str(g.timezone))
