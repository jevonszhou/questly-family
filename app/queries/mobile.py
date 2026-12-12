"""Allowlisted dashboard for native clients. Never serialize member documents directly."""
from ..models import annotate_rewards, list_rewards, quests_for_kid
from ..services.pets import active_pet
from .dashboard import trend


def pet_summary(db, kid_id):
    pet = active_pet(db, kid_id)
    if not pet:
        return None
    return {"id": str(pet["_id"]), **{k: pet.get(k) for k in ("name", "species", "hp", "max_hp", "status")}}


def dashboard(db, kid, local_now, analysis):
    uid = kid["_id"]
    tasks = []
    for quest in quests_for_kid(db, kid, local_now):
        tasks.append({"id": str(quest["_id"]),
                      **{k: quest.get(k) for k in ("title", "points", "state", "period", "version",
                                                  "limit", "done_count", "pending_count", "retry_note")},
                      "steps": [{"id": step["id"], "text": step["text"], "completed": step["id"] in quest["ticked"]}
                                for step in quest.get("subtasks") or []]})
    rewards = [{"id": str(r["_id"]), **{k: r.get(k) for k in ("title", "cost", "left", "sold_out")}}
               for r in annotate_rewards(db, list_rewards(db), kid, local_now)]
    waiting = {"kid_id": uid, "status": "pending"}
    return dict(kid_id=str(uid), points=kid.get("points", 0), pet=pet_summary(db, uid),
                quests=tasks, rewards=rewards, pending={
                    "claims": db.quest_claims.count_documents(waiting),
                    "redemptions": db.redemptions.count_documents(waiting)},
                trend=trend(db, uid, local_now, 7) if analysis else None)
