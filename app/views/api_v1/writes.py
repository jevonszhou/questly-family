"""Member-scoped commands. Only a fresh commit can trigger a notification."""
import re
from flask import abort, g, jsonify, request

from ...db import get_db
from ...models import list_parents, oid, period_key
from ...notify import notify_many
from ...queries.mobile import pet_summary
from ...services.commands import Conflict, execute
from ...services.points import apply_points_in_session
from ...services.quests import decide_quest_claim, set_step, submit_claim
from ...services.redemptions import decide_redemption, redeem
from ..helpers import check_goal_reached, local_now
from . import bp
from .common import integer, payload, require_member, string


def request_key():
    key = request.headers.get("Idempotency-Key", "")
    if not re.fullmatch(r"[a-zA-Z0-9._:-]{1,128}", key):
        abort(422, "请提供有效的请求编号。")
    return key


def run(data, apply):
    try:
        return execute(get_db(), g.user, request_key(), request.path, data, apply)
    except Conflict as error:
        abort(409, str(error))


def result(data, apply, *, notify=None, goal=False):
    receipt, replay = run(data, apply)
    db = get_db()
    kid_id = receipt["kid_id"]
    if not replay:
        if notify:
            notify_many(db, list_parents(db), "approval_waiting", notify, "请在审核中心处理。")
        if goal:
            check_goal_reached(db, kid_id)
    wallet = db.users.find_one({"_id": kid_id}, {"points": 1})
    record_id = receipt["_id"]
    kind = receipt["kind"]
    info = dict(id=str(record_id), kind=kind, kid_id=str(kid_id), replayed=replay,
                points=wallet.get("points", 0) if wallet else None, pet=pet_summary(db, kid_id))
    if kind == "step":
        doc = db.quest_progress.find_one({"_id": record_id}) or {}
        info.update(version=doc.get("version"), completed=receipt["step_id"] in doc.get("done", []),
                    step_id=receipt["step_id"], period=receipt["period"])
    elif kind == "adjustment":
        info.update(status="posted", transaction_id=str(record_id))
    else:
        table = db.quest_claims if kind == "claim" else db.redemptions
        doc = table.find_one({"_id": record_id})
        if not doc:
            abort(404)
        info.update(status=doc["status"])
        for field in ("transaction_id", "debit_transaction_id", "refund_transaction_id"):
            if doc.get(field):
                info[field] = str(doc[field])
    return jsonify(info)


def assigned(tx, quest_id, period, stamp):
    quest = get_db().quests.find_one({"_id": oid(quest_id), "active": True}, session=tx)
    if not quest or (quest.get("assigned_to") and g.user["_id"] not in quest["assigned_to"]):
        abort(404)
    if period_key(quest.get("repeat", "daily"), stamp) != period:
        abort(409, "任务周期已变化，请重新获取今日任务。")
    return quest


@bp.put("/me/quests/<quest_id>/steps/<step_id>")
def step(quest_id, step_id):
    require_member("kid")
    data = payload("completed", "version", "period")
    if type(data.get("completed")) is not bool:
        abort(422)
    version = integer(data, "version", 0, 2**53 - 1)
    period = string(data, "period", 20)

    def apply(tx, key):
        quest = assigned(tx, quest_id, period, local_now())
        if not any(s["id"] == step_id for s in quest.get("subtasks") or []):
            abort(404)
        row = set_step(get_db(), tx, quest, g.user["_id"], period, step_id, data["completed"], version)
        if not row:
            abort(409, "其他设备已更新进度，请刷新任务。")
        return dict(kind="step", _id=row["_id"], kid_id=g.user["_id"], step_id=step_id, period=period)

    return result(data, apply)


@bp.post("/me/quests/<quest_id>/claims")
def claim(quest_id):
    require_member("kid")
    data = payload("period", "submit_note")
    period = string(data, "period", 20)
    note = string(data, "submit_note", 240, optional=True)

    def apply(tx, key):
        stamp = local_now()
        quest = assigned(tx, quest_id, period, stamp)
        row, error = submit_claim(get_db(), quest["_id"], g.user["_id"], stamp, key, note, tx=tx)
        if error:
            abort(422, error)
        return dict(kind="claim", _id=row["_id"], kid_id=g.user["_id"])

    return result(data, apply, notify=f"{g.user['name']} 提交了任务申请")


@bp.post("/me/rewards/<reward_id>/redemptions")
def redemption(reward_id):
    require_member("kid")
    data = payload("expected_cost")
    expected = integer(data, "expected_cost", 1, 2**31 - 1)

    def apply(tx, key):
        db = get_db()
        reward = db.rewards.find_one({"_id": oid(reward_id), "active": True}, session=tx)
        if not reward:
            abort(404)
        if reward["cost"] != expected:
            abort(409, "奖励价格已变化，请重新确认。")
        try:
            row, error = redeem(db, g.user, reward, local_now(), key, tx=tx)
        except ValueError as error:
            abort(422, str(error))
        if error:
            abort(422, error)
        return dict(kind="redemption", _id=row["_id"], kid_id=g.user["_id"])

    return result(data, apply, notify=f"{g.user['name']} 兑换了奖励")


@bp.post("/parent/kids/<kid_id>/adjustments")
def adjustment(kid_id):
    require_member("parent")
    data = payload("delta", "reason")
    delta = integer(data, "delta", -1000, 1000)
    reason = string(data, "reason", 240)
    if not delta:
        abort(422)

    def apply(tx, key):
        db = get_db()
        kid = db.users.find_one({"_id": oid(kid_id), "role": "kid"}, session=tx)
        if not kid:
            abort(404)
        if kid.get("status") == "inactive":
            abort(422, "孩子账户已停用。")
        updated, entry = apply_points_in_session(
            db, tx, kid["_id"], delta, reason, g.user, "parent_award" if delta > 0 else "parent_deduct",
            idempotency_key=key, source_type="manual")
        if not updated:
            abort(422, "余额不足。")
        return dict(kind="adjustment", _id=entry["_id"], kid_id=kid["_id"])

    return result(data, apply, goal=delta > 0)


@bp.post("/parent/claims/<record_id>/decision", defaults={"claim_record": True})
@bp.post("/parent/redemptions/<record_id>/decision", defaults={"claim_record": False})
def decision(record_id, claim_record):
    require_member("parent")
    data = payload("decision", "review_note") if claim_record else payload("decision")
    if data.get("decision") not in ("approve", "reject"):
        abort(422)
    approve = data["decision"] == "approve"
    note = string(data, "review_note", 240, optional=True)

    def apply(tx, key):
        db = get_db()
        collection = db.quest_claims if claim_record else db.redemptions
        previous = collection.find_one({"_id": oid(record_id)}, session=tx)
        if not previous:
            abort(404)
        if previous["status"] != "pending":
            abort(409, "该记录已处理。")
        child = db.users.find_one({"_id": previous["kid_id"], "role": "kid"}, session=tx)
        if not child or (approve and child.get("status") == "inactive"):
            abort(422, "孩子账户不可用。")
        if claim_record:
            row = decide_quest_claim(db, record_id, approve, g.user, note, tx=tx)
        else:
            row = decide_redemption(db, record_id, approve, g.user, tx=tx)
        if not row:
            abort(409)
        return dict(kind="claim" if claim_record else "redemption", _id=row["_id"], kid_id=row["kid_id"])

    return result(data, apply, goal=claim_record == approve)
