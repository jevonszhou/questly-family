"""Summaries shared by the family dashboard and the membership report."""
from datetime import datetime, time, timedelta

from ..models import annotate_rewards, history_for, quests_for_kid
from ..services.pets import active_pet


def trend(db, kid_id, local_now, days):
    """Use family calendar days. A refund is never an earned point."""
    start = local_now.date() - timedelta(days=days - 1)
    end = local_now.date() + timedelta(days=1)
    rows = {(start + timedelta(days=i)).isoformat():
            {"earned": 0, "spent": 0, "refund": 0} for i in range(days)}
    query = {"created_at": {"$gte": datetime.combine(start, time.min, local_now.tzinfo),
                            "$lt": datetime.combine(end, time.min, local_now.tzinfo)}}
    if kid_id is not None:
        query["kid_id"] = kid_id
    day = {"$dateToString": {"date": "$created_at", "format": "%Y-%m-%d",
                             "timezone": str(local_now.tzinfo)}}
    pipeline = [
        {"$match": query},
        {"$group": {"_id": {"date": day, "kind": "$kind", "credit": {"$gt": ["$delta", 0]}},
                    "amount": {"$sum": "$delta"}}},
    ]
    for item in db.transactions.aggregate(pipeline):
        key = item["_id"]
        amount = item["amount"]
        field = "refund" if key.get("kind") == "refund" else ("earned" if amount > 0 else "spent")
        rows[key["date"]][field] += abs(amount)
    totals = {k: sum(row[k] for row in rows.values()) for k in ("earned", "spent", "refund")}
    highest = max(1, *(row["earned"] for row in rows.values()))
    totals["days"] = [{"date": d, **row, "height": round(100 * row["earned"] / highest)}
                      for d, row in rows.items()]
    return totals


def overview(db, kid, local_now, days, can_analyze):
    kid_id = kid["_id"]
    pending = {"kid_id": kid_id, "status": "pending"}
    claims = list(db.quest_claims.find(pending).sort("created_at", 1).limit(3))
    orders = list(db.redemptions.find(pending).sort("created_at", 1).limit(3))
    tasks = quests_for_kid(db, kid, local_now)
    rewards = db.rewards.find({"active": True}).sort([("cost", 1), ("title", 1)]).limit(3)
    return dict(
        kid=kid, pet=active_pet(db, kid_id), claims=claims, redemptions=orders,
        claim_count=db.quest_claims.count_documents(pending),
        order_count=db.redemptions.count_documents(pending),
        tasks=tasks, done=sum(q["done_count"] for q in tasks),
        target=sum(q["limit"] for q in tasks),
        rewards=annotate_rewards(db, rewards, kid, local_now),
        activity=history_for(db, kid_id, limit=6),
        period=days, trend=trend(db, kid_id, local_now, days) if can_analyze else None,
    )
