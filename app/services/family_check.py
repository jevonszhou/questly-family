"""Read-only reconciliation before release, rollback or a separate migration."""

from collections import Counter


def count_over_limit(db, session):
    limits = {quest["_id"]: max(1, int(quest.get("times_per_period") or 1))
              for quest in db.quests.find({}, {"times_per_period": 1}, session=session)}
    periods = db.quest_claims.aggregate([
        {"$match": {"status": {"$in": ["pending", "approved"]}}},
        {"$group": {"_id": {"quest": "$quest_id", "kid": "$kid_id", "period": "$period"}, "count": {"$sum": 1}}},
    ], session=session)
    return sum(row["count"] > limits[row["_id"]["quest"]] for row in periods if row["_id"].get("quest") in limits)


def check_family(db):
    counts = Counter({
        "over_current_quest_limit": 0, "pending_redemptions": 0, "pending_orders_without_snapshot": 0,
        "pending_orders_without_matching_debit": 0, "pending_periodic_orders_without_usage": 0,
        "negative_stock_usage": 0, "child_balances_different_from_ledger": 0, "ledger_discontinuities": 0,
        "active_pet_hp_different_from_last_event": 0, "linked_pet_events_without_transaction": 0,
    })
    with db.client.start_session(snapshot=True) as session:
        counts["over_current_quest_limit"] = count_over_limit(db, session)
        for order in db.redemptions.find({"status": "pending"}, session=session):
            counts["pending_redemptions"] += 1
            if not order.get("stock_snapshot"):
                counts["pending_orders_without_snapshot"] += 1
            debit = db.transactions.find_one({
                "_id": order.get("debit_transaction_id"), "kid_id": order["kid_id"],
                "kind": "redeem", "delta": -order["cost"],
            }, {"_id": 1}, session=session)
            if not debit:
                counts["pending_orders_without_matching_debit"] += 1
            if (reservation := order.get("stock_reservation")) and not db.stock_usage.find_one(
                {**reservation, "used": {"$gt": 0}}, {"_id": 1}, session=session,
            ):
                counts["pending_periodic_orders_without_usage"] += 1

        counts["negative_stock_usage"] = db.stock_usage.count_documents({"used": {"$lt": 0}}, session=session)
        balances = {}
        transactions = db.transactions.find({}, {"kid_id": 1, "balance_before": 1, "balance_after": 1},
                                            session=session).sort([("created_at", 1), ("_id", 1)])
        for entry in transactions:
            kid_id = entry.get("kid_id")
            if kid_id in balances and "balance_before" in entry:
                counts["ledger_discontinuities"] += entry["balance_before"] != balances[kid_id]
            if kid_id and "balance_after" in entry:
                balances[kid_id] = entry["balance_after"]

        for child in db.users.find({"role": "kid"}, {"points": 1}, session=session):
            if child["_id"] in balances and child.get("points", 0) != balances[child["_id"]]:
                counts["child_balances_different_from_ledger"] += 1
        for pet in db.pets.find({"is_active": True}, {"hp": 1}, session=session):
            latest = db.pet_events.find_one({"pet_id": pet["_id"]}, {"hp_after": 1},
                                            sort=[("created_at", -1), ("_id", -1)], session=session)
            if latest and latest.get("hp_after") is not None and latest["hp_after"] != pet.get("hp"):
                counts["active_pet_hp_different_from_last_event"] += 1
        linked = db.pet_events.aggregate([
            {"$match": {"transaction_id": {"$type": "objectId"}}},
            {"$lookup": {"from": "transactions", "localField": "transaction_id", "foreignField": "_id", "as": "entry"}},
            {"$match": {"entry": {"$size": 0}}},
            {"$count": "total"},
        ], session=session)
        counts["linked_pet_events_without_transaction"] = next(linked, {}).get("total", 0)
    return dict(counts)
