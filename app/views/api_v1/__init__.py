"""Opt-in family API, using the existing server-side account and member session."""

import hashlib
import json
from hmac import compare_digest
from re import fullmatch

from flask import Blueprint, abort, current_app, g, jsonify, request

from ...billing import current_analysis_allowed, family_data_allowed
from ...db import get_db, registry
from ...families import (OPEN_FAMILY, current_membership, end_account, profile_ready, renew_account_session,
                         start_account, take_handoff, visible_members)
from ...models import (annotate_rewards, claim_quest, decide_quest_claim, decide_redemption,
                       check_password, get_quest, get_reward, get_user, list_kids, list_rewards, oid, redeem, quests_for_kid,
                       update_quest_step)
from ...services.family_data import TABLES
from ...services.ledger import APPLICATION_STATES, CursorNotFound, KINDS, PET_EVENTS, records_for, related_records_for
from ...services.pets import active_pet
from ...services.points import PointsRequestConflict, PointsRuleError, adjust_manual_points
from ...services.redemptions import RefundUnavailable, display_redemptions
from ...services.quests import QuestNoteTooLong, normalize_quest_note
from ..auth import (HANDOFF_COOKIE, _rate_limited, account_destination, account_next_action,
                    lock_member, password_sign_in, unlock_member)
from ..billing import analysis_data, export_family_data, export_table
from ..helpers import check_goal_reached, local_now
from ..kid import notify_claim_waiting, notify_redemption_waiting
from ..partial import flow_binding, home_binding, member_scope
from ..preview import _trend
from . import representations as view

bp = Blueprint("api_v1", __name__, url_prefix="/api/v1")


def problem(status, code, message=None):
    return jsonify(error={"code": code, **({"message": message} if message else {})}), status


def family_in_scope(family_id):
    allowed = current_app.config["FAMILY_API_V1_FAMILIES"]
    return allowed is None or str(family_id) in allowed


def can_start_session(account):
    if current_app.config["FAMILY_API_V1_FAMILIES"] is None:
        return True
    if not profile_ready(account):
        return False
    root = registry()
    try:
        membership = current_membership(root, account["_id"])
    except ValueError:
        return False
    return bool(membership and family_in_scope(membership["family_id"]) and root.families.find_one(
        {"_id": membership["family_id"], **OPEN_FAMILY}, {"_id": 1},
    ))


@bp.errorhandler(CursorNotFound)
@bp.errorhandler(404)
def missing(_error):
    return problem(404, "not_found")


@bp.before_request
def authorize():
    if request.endpoint in {"api_v1.bootstrap", "api_v1.sign_in"}:
        return None
    if not g.account:
        return problem(401, "sign_in_required")
    if "X-Questly-Flow" in request.headers:
        binding = flow_binding(request.headers["X-Questly-Flow"])
        if not binding or not compare_digest(binding.encode(), request.headers.get("X-Questly-Binding", "").encode()):
            return problem(409, "member_scope_changed")
        g.flow_token = binding
    if request.endpoint in {"api_v1.current_session", "api_v1.unlock", "api_v1.lock",
                            "api_v1.renew", "api_v1.sign_out"}:
        return None
    if not g.user:
        return problem(403, "member_unlock_required")
    if request.method in ("PUT", "POST"):
        scope = request.headers.get("X-Questly-Scope", "").encode()
        if not compare_digest(scope, member_scope().encode()):
            return problem(409, "member_scope_changed")
    return None


@bp.after_request
def tag_home_read(response):
    if getattr(g, "flow_token", None):
        response.headers["X-Questly-Flow-Binding"] = g.flow_token
    # Preserve the JSON contract for existing clients. Each
    # request must independently pass the original authorization checks.
    if (request.method == "GET" and response.status_code == 200
            and request.endpoint in {"api_v1.current_session", "api_v1.dashboard", "api_v1.pending"}
            and request.headers.get("X-Questly-Home") == "1"):
        binding = home_binding()
        if binding:
            response.headers["X-Questly-Home-Binding"] = binding
    return response


@bp.errorhandler(422)
def invalid(_error):
    return problem(422, "invalid_input")


def payload():
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        abort(422)
    return body


def text(body, field, limit, *, required=False):
    value = body.get(field, "")
    if not isinstance(value, str):
        abort(422)
    value = value.strip()
    if len(value) > limit or (required and not value):
        abort(422)
    return value


def key():
    value = request.headers.get("Idempotency-Key", "")
    if not fullmatch(r"[a-zA-Z0-9_-]{16,80}", value):
        abort(422)
    return "api-v1:" + value


def require_role(role):
    if g.user["role"] != role:
        abort(403)


@bp.errorhandler(403)
def forbidden(_error):
    return problem(403, "forbidden")


def child_for(db, *, choose_default=False, kid_id=None):
    if kid_id is None:
        kid_id = request.args.get("kid_id")
    if g.user["role"] == "kid":
        if kid_id is not None and oid(kid_id) != g.user["_id"]:
            abort(404)
        return g.user
    if kid_id is None and choose_default:
        kids = list_kids(db)
        return kids[0] if kids else None
    if kid_id is None:
        abort(422)
    child = get_user(db, kid_id)
    if not child or child["role"] != "kid" or child.get("status") == "inactive":
        abort(404)
    return child


def limit():
    value = request.args.get("limit", "30")
    if not fullmatch(r"[0-9]{1,3}", value) or not 1 <= int(value) <= 100:
        abort(422)
    return int(value)


def before_id():
    before = request.args.get("before")
    if before is not None and not oid(before):
        abort(422)
    return before


def page_response(page, representation):
    return jsonify(items=[representation(row) for row in page["rows"]], next_cursor=page["next_cursor"])


def password(data, key="password"):
    value = data.get(key, "")
    if not isinstance(value, str) or len(value) > 128:
        abort(422)
    return value


@bp.errorhandler(429)
def too_many_attempts(_error):
    return problem(429, "rate_limited")


@bp.get("/session/bootstrap")
def bootstrap():
    return jsonify(csrf_token=current_app.jinja_env.globals["csrf_token"]())


@bp.post("/session/login")
def sign_in():
    if g.account or g.huawei_setup:
        return problem(409, "account_session_exists")
    data = payload()
    account = password_sign_in(text(data, "identity", 320, required=True), password(data))
    if not account or not can_start_session(account) or not start_account(account, verified=True):
        return problem(401, "sign_in_failed")
    return jsonify(next=account_destination(account), next_action=account_next_action(account))


@bp.post("/session/unlock")
def unlock():
    if not g.family_id:
        return problem(403, "family_required")
    if g.user:
        return problem(409, "lock_member_first")
    data = payload()
    member = get_db().users.find_one(visible_members({"_id": oid(text(data, "member_id", 24, required=True))}))
    if not member:
        abort(404)
    if not unlock_member(member, text(data, "pin", 6, required=True), setup_password=password(data)):
        return problem(403, "pin_rejected")
    return jsonify(member_id=str(member["_id"]))


@bp.post("/session/lock")
def lock():
    lock_member()
    return "", 204


@bp.post("/session/renew")
def renew():
    if _rate_limited(registry(), "account-api-renew", str(g.account["_id"])):
        abort(429)
    supplied = password(payload())
    if not supplied or not check_password(g.account, supplied):
        return problem(403, "reauthentication_required")
    renewed = renew_account_session()
    if not renewed:
        return problem(401, "sign_in_required")
    return jsonify(expires_at=view.json_value(renewed["expires_at"]),
                   scope=member_scope() if g.user else None)


@bp.post("/session/logout")
def sign_out():
    from ..biometric import revoke_on_logout
    revoke_on_logout()
    take_handoff(request.cookies.get(HANDOFF_COOKIE))
    end_account()
    response = current_app.make_response(("", 204))
    response.delete_cookie(HANDOFF_COOKIE, secure=True, httponly=True, samesite="Strict")
    return response


@bp.get("/session")
def current_session():
    capabilities = []
    if g.user:
        capabilities = ["ledger", "pet_events", "dashboard", "dashboard_content_version",
                        "notifications", "operation_status", "wallet", "pet_detail"]
        if g.user["role"] == "parent":
            capabilities += ["catalog_management", "points_rules"]
            if g.is_family_parent:
                capabilities.append("family_management")
        capabilities += (["adjust_points", "review", "claim_detail", "redemption_detail"]
                         if g.user["role"] == "parent" else
                         ["submit_quest", "redeem_reward", "my_quests", "my_rewards", "my_claims", "my_redemptions"])
        if current_analysis_allowed():
            capabilities.append("points_trend")
        if family_data_allowed():
            capabilities += ["family_analysis", "family_export"]
    members = get_db().users.find(visible_members(), {"name": 1, "avatar": 1, "role": 1}) if g.family_id and not g.user else []
    children = list_kids(get_db()) if g.user and g.user["role"] == "parent" else []
    return jsonify(
        member=view.member(g.user) if g.user else None,
        children=[{"id": str(item["_id"]), **view.fields(item, "name", "avatar")} for item in children],
        available_members=[{"id": str(item["_id"]), **view.fields(item, "name", "avatar", "role")} for item in members],
        capabilities=capabilities, family_id=view.json_value(g.family_id),
        timezone=g.timezone.key, language=g.locale, scope=member_scope() if g.user else None,
        csrf_token=current_app.jinja_env.globals["csrf_token"](),
    )


def dashboard_response(days, **data):
    # This token identifies only the visible representation for this member and period.
    material = json.dumps([member_scope(), days, data], sort_keys=True, separators=(",", ":"))
    return jsonify(**data, content_version=hashlib.sha256(material.encode()).hexdigest())


@bp.get("/dashboard")
def dashboard():
    days = request.args.get("days", "7")
    if days not in ("7", "30"):
        abort(422)
    db = get_db()
    child = child_for(db, choose_default=True)
    if child is None:
        return dashboard_response(days, child=None, pet=None, tasks=[], rewards=[], pending=None, trend=None)
    local = local_now()
    child_id = child["_id"]
    tasks = quests_for_kid(db, child, local)
    rewards = annotate_rewards(db, list_rewards(db), child, local)
    pet = active_pet(db, child_id)
    pending = {"kid_id": child_id, "status": "pending"}
    trend = None
    if current_analysis_allowed():
        trend = [view.fields(day, "day", "credit", "debit") for day in _trend(db, child_id, local, int(days))["points"]]
    native = request.headers.get("X-Questly-Home") == "1" and home_binding()
    return dashboard_response(days,
        child=view.member(child),
        rewards=[view.reward(row) for row in rewards],
        pet={"id": str(pet["_id"]), **view.fields(pet, "name", "species", "hp", "max_hp")} if pet else None,
        tasks=[dict(view.task(task), repeat=task.get("repeat", "daily")) if native else view.task(task)
               for task in tasks],
        pending={"claims": db.quest_claims.count_documents(pending), "redemptions": db.redemptions.count_documents(pending)},
        trend=trend,
    )


def list_filter(key_name, allowed):
    require_role("kid")
    if any(k not in (key_name, "q", "limit", "before") or len(values) != 1
           for k, values in request.args.lists()):
        abort(422)
    value = request.args.get(key_name, "")
    search = request.args.get("q", "")
    if (value and value not in allowed) or len(search) > 120:
        abort(422)
    return value, search.strip()


def catalog_page(rows, include, search, representation):
    # Match the ordering and availability shown by the existing dashboard.
    size, cursor = limit(), oid(before_id())
    items = []
    for row in rows:
        if not include(row) or search.casefold() not in row["title"].casefold():
            continue
        if cursor:
            if row["_id"] == cursor:
                cursor = None
            continue
        items.append(row)
        if len(items) > size:
            break
    if cursor:
        abort(404)
    return page_response({"rows": items[:size], "next_cursor": str(items[size-1]["_id"])
                          if len(items) > size else None}, representation)


@bp.get("/me/quests")
def my_quests():
    state, search = list_filter("state", ("open", "pending", "done"))
    return catalog_page(quests_for_kid(get_db(), g.user, local_now()),
                        lambda q: not state or q["state"] == state, search, view.task)


@bp.get("/me/rewards")
def my_rewards():
    availability, search = list_filter("availability", ("available", "sold_out"))
    db = get_db()
    return catalog_page(annotate_rewards(db, list_rewards(db), g.user, local_now()),
                        lambda r: not availability or r["sold_out"] == (availability == "sold_out"),
                        search, view.reward)


def my_history(category):
    status, search = list_filter("status", APPLICATION_STATES)
    db = get_db()
    page = related_records_for(db, g.user["_id"], category, category=status, search=search,
                               before=before_id(), limit=limit(), strict_cursor=True)
    if category == "redemptions":
        page["rows"] = display_redemptions(db, page["rows"])
        return page_response(page, view.redemption)
    return page_response(page, view.claim)


@bp.get("/me/claims")
def my_claims():
    return my_history("claims")


@bp.get("/me/redemptions")
def my_redemptions():
    return my_history("redemptions")


def parent_record(collection, ident):
    require_role("parent")
    if request.args:
        abort(422)
    record = collection.find_one({"_id": oid(ident)})
    if not record:
        abort(404)
    return record


@bp.get("/parent/claims/<claim_id>")
def claim_detail(claim_id):
    return jsonify(claim=view.claim(parent_record(get_db().quest_claims, claim_id)))


@bp.get("/parent/redemptions/<redemption_id>")
def redemption_detail(redemption_id):
    db = get_db()
    row = parent_record(db.redemptions, redemption_id)
    return jsonify(redemption=view.redemption(display_redemptions(db, [row])[0]))


def accessible_quest(db, quest_id):
    quest = get_quest(db, quest_id)
    if not quest or not quest.get("active") or (quest.get("assigned_to") and g.user["_id"] not in quest["assigned_to"]):
        abort(404)
    return quest


@bp.put("/me/quests/<quest_id>/steps/<step_id>")
def step(quest_id, step_id):
    require_role("kid")
    data = payload()
    version = data.get("progress_version")
    if type(data.get("completed")) is not bool or not isinstance(version, str) or not 1 <= len(version) <= 100:
        abort(422)
    db = get_db()
    quest = accessible_quest(db, quest_id)
    result = update_quest_step(db, quest, g.user, local_now(), step_id, data["completed"], version)
    if result is None:
        abort(404)
    if result["conflict"]:
        return problem(409, "progress_changed")
    return jsonify(completed_steps=sorted(result["done"]), progress_version=result["revision"])


@bp.post("/me/quests/<quest_id>/claims")
def submit_claim(quest_id):
    require_role("kid")
    data = payload()
    db = get_db()
    quest = accessible_quest(db, quest_id)
    item, error = claim_quest(db, quest, g.user, local_now(), key(), submit_note=text(data, "submit_note", 240))
    if error:
        return problem(409, "claim_conflict", error)
    if not item.get("replayed"):
        notify_claim_waiting(db, g.user, quest, item)
    return jsonify(claim=view.claim(item)), 200 if item.get("replayed") else 201


@bp.get("/parent/pending")
def pending():
    require_role("parent")
    db = get_db()
    query = {"status": "pending"}
    if "kid_id" in request.args:
        query["kid_id"] = child_for(db)["_id"]
    category = request.args.get("category", "claims")
    collections = {"claims": (db.quest_claims, view.claim), "redemptions": (db.redemptions, view.redemption)}
    if category not in collections:
        abort(422)
    collection, representation = collections[category]
    cursor = oid(before_id())
    if cursor:
        marker = collection.find_one({**query, "_id": cursor}, {"created_at": 1})
        if not marker or not marker.get("created_at"):
            abort(404)
        query["$or"] = [
            {"created_at": {"$gt": marker["created_at"]}},
            {"created_at": marker["created_at"], "_id": {"$gt": cursor}},
        ]
    size = limit()
    rows = list(collection.find(query).sort([("created_at", 1), ("_id", 1)]).limit(size + 1))
    items = rows[:size]
    if category == "redemptions":
        items = display_redemptions(db, items)
    return page_response({"rows": items, "next_cursor": str(rows[size - 1]["_id"]) if len(rows) > size else None},
                         representation)


def decision(data):
    status = data.get("decision")
    if status not in ("approve", "reject"):
        abort(422)
    return status == "approve"


def decided_item(collection, item_id, approve, review_note=None):
    current = collection.find_one({"_id": oid(item_id)})
    if not current:
        abort(404)
    if (current.get("status") == ("approved" if approve else "rejected")
            and current.get("decided_by_id") == g.user["_id"]
            and (review_note is None or (current.get("review_note") or "") == review_note)):
        return current
    return None


@bp.post("/parent/claims/<claim_id>/decision")
def review_claim(claim_id):
    require_role("parent")
    data = payload()
    approve = decision(data)
    try:
        note = normalize_quest_note(text(data, "review_note", 240))
    except QuestNoteTooLong:
        abort(422)
    db = get_db()
    item = decide_quest_claim(db, claim_id, approve, g.user, review_note=note)
    if not item:
        item = decided_item(db.quest_claims, claim_id, approve, note)
        if not item:
            return problem(409, "already_decided")
    elif approve:
        check_goal_reached(db, item["kid_id"])
    return jsonify(claim=view.claim(item))


@bp.post("/parent/kids/<kid_id>/adjustments")
def adjustment(kid_id):
    require_role("parent")
    data = payload()
    delta = data.get("delta")
    db = get_db()
    child = child_for(db, kid_id=kid_id)
    try:
        updated, entry = adjust_manual_points(
            db, child["_id"], delta, data.get("reason"), g.user, idempotency_key=key(),
        )
    except PointsRuleError as error:
        return problem(422, "invalid_input", str(error))
    except PointsRequestConflict as error:
        return problem(409, "request_conflict", str(error))
    if not updated:
        return problem(409, "adjustment_conflict")
    if delta > 0 and not entry.get("replayed"):
        check_goal_reached(db, updated["_id"])
    return jsonify(entry=view.ledger(entry), points=updated["points"]), 200 if entry.get("replayed") else 201


@bp.post("/me/rewards/<reward_id>/redemptions")
def submit_redemption(reward_id):
    require_role("kid")
    data = payload()
    quote = data.get("quoted_cost")
    if type(quote) is not int or quote <= 0:
        abort(422)
    db = get_db()
    reward = get_reward(db, reward_id)
    if not reward:
        abort(404)
    item, error = redeem(db, g.user, reward, local_now(), key(), quoted_cost=quote)
    if error:
        return problem(409, "redemption_conflict", error)
    if not item.get("replayed"):
        notify_redemption_waiting(db, g.user, reward, item)
    return jsonify(redemption=view.redemption(display_redemptions(db, [item])[0])), 200 if item.get("replayed") else 201


@bp.post("/parent/redemptions/<redemption_id>/decision")
def review_redemption(redemption_id):
    require_role("parent")
    data = payload()
    approve = decision(data)
    quote = data.get("quoted_refund")
    if "quoted_refund" in data and (approve or type(quote) is not int or quote <= 0):
        abort(422)
    db = get_db()
    try:
        item = decide_redemption(db, redemption_id, approve, g.user, quoted_refund=quote)
    except RefundUnavailable as error:
        return problem(409, "refund_conflict", str(error))
    if not item:
        item = decided_item(db.redemptions, redemption_id, approve)
        if item and quote is not None and quote != item.get("refund_amount"):
            return problem(409, "refund_conflict")
        if not item:
            return problem(409, "already_decided")
    elif not approve:
        check_goal_reached(db, item["kid_id"])
    return jsonify(redemption=view.redemption(display_redemptions(db, [item])[0]))


@bp.get("/ledger")
def ledger():
    db = get_db()
    child = child_for(db)
    kind = request.args.get("kind", "")
    if kind and kind not in KINDS and kind != "other":
        abort(422)
    search = request.args.get("q", "")
    if len(search) > 120:
        abort(422)
    page = records_for(db, child["_id"], kind=kind, search=search,
                       before=before_id(), limit=limit(), strict_cursor=True)
    return page_response(page, view.ledger)


@bp.get("/pet-events")
def pet_events():
    db = get_db()
    child = child_for(db)
    category = request.args.get("type", "")
    if category and category not in PET_EVENTS:
        abort(422)
    page = related_records_for(db, child["_id"], "pets", category=category,
                               before=before_id(), limit=limit(), strict_cursor=True)
    return page_response(page, view.pet_event)


@bp.get("/parent/analysis")
def analysis():
    if not family_data_allowed():
        abort(403)
    return jsonify(analysis_data(get_db(), g.timezone))


@bp.post("/parent/exports")
def exports():
    if not family_data_allowed():
        abort(403)
    data = payload()
    # Never widen an unrecognised selection to the entire family or table.
    if data == {"format": "json"} and not request.args:
        return export_family_data()
    table = data.get("table")
    if (data.get("format") != "csv" or not isinstance(table, str) or table not in TABLES
            or set(data) != {"format", "table"} or set(request.args) - {"column"}):
        abort(422)
    valid = {str(i) for i in range(len(TABLES[table][1]))}
    if any(column not in valid for column in request.args.getlist("column")):
        abort(422)
    return export_table(table)


from . import actions, management  # noqa: E402,F401  Register after shared guards.
