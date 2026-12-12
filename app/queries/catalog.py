"""Read models for the family task and reward editors."""
from collections import Counter

from ..models import period_key, quest_times


def progress_by_child(db, quests, kids, local_now):
    """Read current claims in one pass even when a family has several children."""
    periods = {q["_id"]: period_key(q.get("repeat", "daily"), local_now) for q in quests}
    counts = Counter()
    if periods:
        query = {"quest_id": {"$in": list(periods)}, "period": {"$in": list(set(periods.values()))},
                 "status": {"$in": ["pending", "approved"]}}
        for claim in db.quest_claims.find(query, {"kid_id": 1, "quest_id": 1, "period": 1, "status": 1}):
            if periods.get(claim["quest_id"]) == claim["period"]:
                counts[claim["quest_id"], claim["kid_id"], claim["status"]] += 1
    for task in quests:
        task["progress"] = []
        for child in kids:
            if task.get("assigned_to") and child["_id"] not in task["assigned_to"]:
                continue
            key = task["_id"], child["_id"]
            approved = counts[(*key, "approved")]
            pending = counts[(*key, "pending")]
            task["progress"].append(dict(child=child, approved=approved, pending=pending,
                                         left=max(0, quest_times(task) - approved - pending)))
    return quests
