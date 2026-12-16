"""Read-only presentation data shared by the two preview dashboards."""

from datetime import date, datetime, time, timedelta, timezone

from flask import g, jsonify, render_template, request, url_for

from ..billing import current_analysis_allowed, family_data_allowed
from ..db import get_db
from ..models import annotate_rewards, list_kids, list_rewards, oid, quests_for_kid
from ..services.points import EARNED_KINDS
from ..services.ledger import (APPLICATION_STATES, KINDS, OTHER, PET_EVENTS,
                               records_for, related_records_for)
from ..services.pets import active_pet
from ..services.redemptions import display_redemptions
from .helpers import local_now
from .partial import PARTIAL_HEADER, member_scope, navigation_enabled, preview_layout


def selected_child():
    if g.user["role"] == "kid":
        return g.user
    if "preview_child" not in g:
        member = oid(request.view_args.get("kid_id") or request.args.get("kid"))
        g.preview_children = list_kids(get_db())
        g.preview_child = next(
            (kid for kid in g.preview_children if kid["_id"] == member),
            g.preview_children[0] if g.preview_children else None,
        )
    return g.preview_child


def all_children_selected():
    # A kid id also anchors navigation to the wallet and pet. Only a picker choice narrows these lists.
    return (g.user["role"] == "parent" and request.args.get("show") != "child"
            and (request.endpoint in {"parent.quests", "parent.approvals"}
                 or (request.endpoint == "parent.kid_detail" and request.args.get("tab") == "history")))


def preview_context():
    is_child = g.user["role"] == "kid"
    child = selected_child()
    selected = str(child["_id"]) if child else ""
    home = "kid.home" if is_child else "parent.dashboard"
    ledger = "kid.stuff" if is_child else "parent.kid_detail"
    pet = "kid.pet" if is_child else "parent.kid_pet"
    gift = "kid.shop" if is_child else "parent.rewards"

    def link(key, text, endpoint, *, partial=False, **params):
        return {"key": key, "text": text, "endpoint": endpoint,
                "url": url_for(endpoint, **params), "partial": partial}

    kid_param = {"kid": selected} if selected and not is_child else {}
    member_param = {} if is_child else {"kid_id": selected}
    show_all = all_children_selected()
    family_filter = {} if is_child else {"show": "all"}
    items = [link("home", "我的首页" if is_child else "家庭总览", home, partial=True, **kid_param)]
    if not is_child:
        items.append(link("family", "家庭与孩子", "parent.family", partial=True, **kid_param))
    items.append(link("tasks", "我的任务" if is_child else "任务管理",
                      "kid.tasks" if is_child else "parent.quests", partial=True, **kid_param, **family_filter))
    if not is_child:
        items.append(link("pending", "审核申请", "parent.approvals", partial=True, **kid_param, **family_filter))
    if child:
        items.append(link("wallet", "积分账户", ledger, partial=True, **member_param))
    items.append(link("gift", "奖励兑换", gift, partial=True, **kid_param))
    if child:
        items.extend([
            link("pet", "宠物状态", pet, partial=True, **member_param),
            link("history", "历史记录", ledger, tab="history", partial=True, **member_param, **family_filter),
        ])
    if not is_child:
        if family_data_allowed():
            items.append(link("data", "数据视图", "billing.data_view", partial=True))
        items.append(link("settings", "系统设置", "parent.settings", partial=True, **kid_param))
    labels = {"home": "首页", "tasks": "任务", "pending": "审核", "wallet": "积分", "gift": "奖励"}
    mobile = [dict(item, text=labels[item["key"]]) for item in items if item["key"] in labels]
    if not is_child:
        mobile = [item for item in mobile if item["key"] != "wallet"]
    active = next((item for item in items if item["endpoint"] == request.endpoint), None)
    if request.endpoint == "parent.pet_rules":
        active = next((item for item in items if item["key"] == "pet"), active)
    if request.endpoint == ledger and request.args.get("tab") == "history":
        active = next((item for item in items if item["key"] == "history"), active)
    extra = {
        "billing.membership": "家庭会员", "billing.order": "会员订单",
        "parent.account": "我的账号", "parent.theme": "选择外观", "kid.theme": "选择外观",
        "parent.pet_rules": "宠物积分规则", "parent.news": "通知", "kid.news": "通知",
    }
    return {
        "preview_ui": True, "preview_child": child, "preview_is_child": is_child,
        "preview_children": [] if is_child else g.preview_children,
        "all_children": show_all,
        "preview_selected": active["key"] if active else "",
        "preview_heading": extra.get(request.endpoint, active["text"] if active else "Questly"),
        "preview_day": local_now(), "preview_nav": items, "preview_mobile": mobile,
    }


def period_response(db, child, local, *, wallet=False):
    """Skip unrelated dashboard and ledger queries on a period-only request."""
    if (not child or request.headers.get(PARTIAL_HEADER) != "wallet-v1"
            or not preview_layout() or (g.user["role"] != "kid" and not navigation_enabled())):
        return None
    days = 30 if request.args.get("days") == "30" else 7
    chart = _trend(db, child["_id"], local, days) if current_analysis_allowed() else None
    data = {"preview_chart": chart}
    if wallet:
        data["wallet_days"] = days
    net = chart["net"] if chart else _period_net(db, child["_id"], local, days)
    return jsonify(schema="wallet-v1", scope=member_scope(), kid=str(child["_id"]),
                   days=days, net=net, trend=render_template("preview/trend.html", **data))


def dashboard_preview(db, child, local, *, quests=None, rewards=None):
    period = 30 if request.args.get("days") == "30" else 7
    return {
        "preview_pet": active_pet(db, child["_id"]),
        "preview_tasks": quests_for_kid(db, child, local) if quests is None else quests,
        "preview_rewards": annotate_rewards(db, list_rewards(db), child, local) if rewards is None else rewards,
        "preview_chart": _trend(db, child["_id"], local, period) if current_analysis_allowed() else None,
    }


def _period_filter(child_id, local, period):
    today = local.date()
    first = today - timedelta(days=period - 1)
    since = datetime.combine(first, time.min, local.tzinfo)
    until = datetime.combine(today + timedelta(days=1), time.min, local.tzinfo)
    return {"kid_id": child_id, "created_at": {"$gte": since, "$lt": until}}


def _period_net(db, child_id, local, period):
    # A child can see their own net change even without the family analysis chart.
    result = db.transactions.aggregate([
        {"$match": _period_filter(child_id, local, period)},
        {"$group": {"_id": None, "net": {"$sum": "$delta"}}},
    ])
    return next(result, {"net": 0})["net"]


def _trend(db, child_id, local, period):
    query = _period_filter(child_id, local, period)
    first = query["created_at"]["$gte"].date()
    today = local.date()
    days = [first + timedelta(days=index) for index in range(period)]
    totals = {day: [0, 0] for day in days}
    net = 0
    entries = db.transactions.find(
        query,
        {"created_at": 1, "delta": 1, "kind": 1},
    )
    for entry in entries:
        day = entry["created_at"].astimezone(local.tzinfo).date()
        delta = entry["delta"]
        net += delta
        if delta < 0 or entry.get("kind") in EARNED_KINDS:
            totals[day][1 if delta < 0 else 0] += abs(delta)
    ceiling = max(20, ((max(row[0] for row in totals.values()) + 19) // 20) * 20)
    points = []
    for index, day in enumerate(days):
        credit, debit = totals[day]
        points.append({
            "x": 100 * index / (period - 1), "y": 100 * (1 - credit / ceiling),
            "day": day, "label": "今天" if day == today else day.strftime("%m/%d"),
            "mark": period == 7 or index % 6 == 0 or day == today,
            "credit": credit, "debit": debit,
        })
    path = [f'M0 {points[0]["y"]:g}']
    for previous, point in zip(points, points[1:]):
        mid = (previous["x"] + point["x"]) / 2
        path.append(f'C{mid:g} {previous["y"]:g} {mid:g} {point["y"]:g} {point["x"]:g} {point["y"]:g}')
    return dict(net=net, points=points, path=" ".join(path), labels=[ceiling * n // 4 for n in range(5)],
                credit=sum(row[0] for row in totals.values()), debit=sum(row[1] for row in totals.values()), period=period)



def records_preview(db, child, local):
    if not preview_layout():
        return {}
    period = 30 if request.args.get("days") == "30" else 7
    kid_id = child["_id"]
    data = {"ledger_kinds": KINDS}
    if request.args.get("tab") != "history":
        chart = _trend(db, kid_id, local, period) if current_analysis_allowed() else None
        data.update(
            preview_pet=active_pet(db, kid_id), preview_chart=chart, wallet_days=period,
            wallet_net=chart["net"] if chart else _period_net(db, kid_id, local, period),
        )
    else:
        if all_children_selected():
            # Only ids from this parent's family may enter the multi-child query.
            selected_child()
            names = {member["_id"]: member["name"] for member in g.preview_children}
            data["history_names"] = names
            kid_id = {"$in": list(names)}
        data.update(history_preview(db, kid_id, local.tzinfo))
    return data


HISTORY_FILTERS = {
    "ledger": {**KINDS, "other": OTHER},
    "applications": APPLICATION_STATES,
    "redemptions": {"pending": "待交付", "approved": "已交付", "rejected": "已拒绝"},
    "pets": PET_EVENTS,
}


def history_preview(db, kid_id, tz):
    mode = request.args.get("records", "ledger")
    if mode not in HISTORY_FILTERS:
        mode = "ledger"
    options = HISTORY_FILTERS[mode]
    category = request.args.get("filter", "")
    query = request.args.get("q", "").strip()[:120]
    start = request.args.get("start", "")[:40]
    end = request.args.get("end", "")[:40]
    ref = request.args.get("ref", "")[:40] if mode in {"ledger", "pets"} else ""
    params = dict(tab="history", records=mode, filter=category if category in options else "",
                  q=query, start=start, end=end)
    timeframe = {}
    error = ""
    try:
        first = date.fromisoformat(start) if start else None
        last = date.fromisoformat(end) if end else None
        if (first and first.isoformat() != start) or (last and last.isoformat() != end):
            raise ValueError("Expected a local date in ISO format")
        if first and last and first > last:
            error = "开始日期不能晚于结束日期。"
        if first:
            timeframe["$gte"] = datetime.combine(first, time.min, tzinfo=tz).astimezone(timezone.utc)
        if last and last != date.max:
            timeframe["$lt"] = datetime.combine(last + timedelta(days=1), time.min, tzinfo=tz).astimezone(timezone.utc)
    except (ValueError, OverflowError):
        error = "请输入有效日期。"

    reference = oid(ref) if ref else None
    page = {"rows": [], "next_cursor": None}
    if not error and (not ref or reference is not None):
        controls = dict(search=query, before=request.args.get("before"), timeframe=timeframe)
        if mode == "ledger":
            page = records_for(db, kid_id, kind=params["filter"], source=reference, **controls)
        else:
            page = related_records_for(db, kid_id, mode, category=params["filter"], transaction=reference, **controls)
    if mode == "redemptions":
        page["rows"] = display_redemptions(db, page["rows"])
    return {"history_mode": mode, "history_options": options, "history_params": params,
            "history_reference": ref, "history_error": error, "history_page": page}
