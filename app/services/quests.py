"""Atomic quest claim approval and reward payout."""

from datetime import datetime, timezone

from bson import ObjectId
from bson.errors import InvalidId
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from .points import apply_points_in_session


def decide_quest_claim(db, claim_id, approve, actor, review_note="", *, tx=None):
    try:
        claim_oid = claim_id if isinstance(claim_id, ObjectId) else ObjectId(str(claim_id))
    except (InvalidId, TypeError):
        return None
    actor = actor or {}
    stamp = datetime.now(timezone.utc)

    def commit(session):
        claim = db.quest_claims.find_one_and_update(
            {"_id": claim_oid, "status": "pending"},
            {"$set": {"status": "approved" if approve else "rejected",
                      "review_note": review_note.strip()[:240],
                      "decided_at": stamp, "decided_by": actor.get("name"),
                      "decided_by_id": actor.get("_id")}},
            return_document=ReturnDocument.AFTER, session=session)
        if not claim:
            return None
        if approve:
            kid, transaction = apply_points_in_session(
                db, session, claim["kid_id"], int(claim["points"]),
                f"任务奖励：{claim['quest_title']}", actor, "quest",
                idempotency_key=f"quest-approve:{claim['_id']}",
                source_type="quest_claim", source_id=claim["_id"], stamp=stamp)
            if not kid:
                raise RuntimeError("无法发放任务积分：孩子账户不存在。")
            claim["transaction_id"] = transaction["_id"]
            db.quest_claims.update_one({"_id": claim_oid},
                                       {"$set": {"transaction_id": transaction["_id"]}},
                                       session=session)
        else:
            db.notifications.insert_one({
                "user_id": claim["kid_id"], "event": "quest_rejected",
                "event_type": "quest_rejected",
                "title": f"{claim['quest_title']} 未通过",
                "body": claim.get("review_note") or "请根据家长提示再次尝试。",
                "read": False, "created_at": stamp,
            }, session=session)
        return claim

    if tx is not None:
        return commit(tx)
    with db.client.start_session() as session:
        return session.with_transaction(commit)


def submit_claim(db, quest_id, kid_id, local_now, idempotency_key=None, note="", *, tx=None):
    """Read the quota and allocate its next sequence in one Mongo snapshot."""
    from ..models import period_key, quest_times, _quest_all_done

    note = note.strip()[:240]
    key = (idempotency_key or "").strip()
    if len(key) > 180:
        return None, "请求编号过长，请刷新页面。"

    def commit(session):
        if key:
            prior = db.quest_claims.find_one({"idempotency_key": key}, session=session)
            if prior:
                if (prior["kid_id"] != kid_id or prior["quest_id"] != quest_id
                        or prior.get("submit_note", "") != note):
                    return None, "提交记录不匹配，请刷新后重试。"
                return dict(prior, replayed=True), None

        quest = db.quests.find_one({"_id": quest_id, "active": True}, session=session)
        if not quest:
            return None, "该任务已下架。"
        if quest.get("assigned_to") and kid_id not in quest["assigned_to"]:
            return None, "该任务未分配给你。"
        kid_query = {"_id": kid_id, "role": "kid", "status": {"$ne": "inactive"}}
        kid = db.users.find_one(kid_query, session=session)
        if not kid:
            return None, "孩子账户已停用。"

        period = period_key(quest.get("repeat", "daily"), local_now)
        scope = {"quest_id": quest_id, "kid_id": kid_id, "period": period}
        limit = quest_times(quest)
        used = db.quest_claims.count_documents(
            {**scope, "status": {"$in": ["pending", "approved"]}}, session=session)
        if used >= limit:
            return None, _quest_all_done(quest, limit)

        steps = quest.get("subtasks") or []
        if steps:
            progress = db.quest_progress.find_one(scope, session=session) or {}
            missing = {step["id"] for step in steps} - set(progress.get("done", []))
            if missing:
                return None, f"还差 {len(missing)} 项步骤，完成后才能提交任务。"

        latest = db.quest_claims.find_one(
            scope, sort=[("seq", -1)], projection={"seq": 1}, session=session)
        seq = int(latest.get("seq") or 0) + 1 if latest else 0
        # Concurrent submissions and deactivation contend on the same child.
        # with_transaction retries the complete quota check on write conflicts.
        db.users.update_one(kid_query, {"$inc": {"claim_version": 1}}, session=session)
        doc = {
            **scope, "seq": seq, "kid_name": kid["name"], "kid_avatar": kid.get("avatar"),
            "quest_title": quest["title"], "quest_emoji": quest.get("emoji", "✅"),
            "points": int(quest["points"]), "subtasks": steps, "submit_note": note,
            "status": "pending", "idempotency_key": key or None,
            "created_at": datetime.now(timezone.utc), "decided_at": None, "decided_by": None,
        }
        db.quest_claims.insert_one(doc, session=session)
        if steps:
            # Retain a version fence so an old client cannot tick a step on the next attempt.
            db.quest_progress.update_one(scope, {"$set": {"done": [], "updated_at": doc["created_at"]},
                                                 "$inc": {"version": 1}}, session=session)
        return doc, None

    if tx is not None:
        return commit(tx)
    for _ in range(3):
        try:
            with db.client.start_session() as session:
                return session.with_transaction(commit)
        except DuplicateKeyError:
            # Re-read both the request and remaining quota, never just bump seq.
            continue
    return None, "任务状态已变化，请刷新后重试。"


def set_step(db, tx, quest, kid_id, period, step_id, completed, version):
    """The caller has checked the assignment and period inside this transaction."""
    scope = {"quest_id": quest["_id"], "kid_id": kid_id, "period": period}
    progress = db.quest_progress.find_one(scope, session=tx) or {}
    if progress.get("version", 0) != version:
        return None
    update = {"$addToSet" if completed else "$pull": {"done": step_id},
              "$inc": {"version": 1}, "$set": {"updated_at": datetime.now(timezone.utc)}}
    return db.quest_progress.find_one_and_update(scope, update, upsert=True, session=tx,
                                                 return_document=ReturnDocument.AFTER)
