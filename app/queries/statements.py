"""Reconcile the stored wallet with signed entries in one MongoDB snapshot."""
from collections import Counter
from datetime import timedelta

from .dashboard import trend


def reconcile(kids, entries):
    amounts = {k["_id"]: {"name": k["name"], "kid_id": k["_id"], "opening": 0, "net": 0,
                          "closing": k.get("points", 0)} for k in kids}
    for record in entries:
        key = record["_id"]
        row = amounts.setdefault(key["kid"], {"name": "未关联账户", "kid_id": key["kid"],
                                               "opening": 0, "net": 0, "closing": 0})
        if key["bucket"] == "later":
            row["closing"] -= record["amount"]
        else:
            row[key["bucket"]] += record["amount"]
    rows = list(amounts.values())
    for row in rows:
        row["difference"] = row["closing"] - row["opening"] - row["net"]
    totals = {k: sum(r[k] for r in rows) for k in ("opening", "net", "closing")}
    return dict(**totals, rows=rows, discrepancies=sum(r["difference"] != 0 for r in rows))


def statement(db, kid_id, start, end):
    """Both arguments are inclusive family-local midnights."""
    days = (end.date() - start.date()).days + 1
    stop = end + timedelta(days=1)
    scope = {"kid_id": kid_id} if kid_id else {}
    # Daily and weekly quotas use their stored periods, once-only tasks use submission time.
    dates = [start.date() + timedelta(days=i) for i in range(days)]
    periods = {day.isoformat() for day in dates}
    periods.update(f"{d.isocalendar().year}-W{d.isocalendar().week:02d}" for d in dates)
    within = {"$gte": start, "$lt": stop}
    claim_filter = {**scope, "$or": [{"period": {"$in": sorted(periods)}},
                                     {"period": {"$in": ["once", None]}, "created_at": within}]}
    bucket = {"$cond": [{"$lt": ["$created_at", start]}, "opening",
                        {"$cond": [{"$lt": ["$created_at", stop]}, "net", "later"]}]}
    with db.client.start_session(snapshot=True) as tx:
        kids = list(db.users.find({"role": "kid"}, {"name": 1, "points": 1, "status": 1},
                                  session=tx).sort("name", 1))
        selected = [k for k in kids if not kid_id or k["_id"] == kid_id]
        if kid_id and not selected:
            return None
        grouped = db.transactions.aggregate([
            {"$match": scope},
            {"$group": {"_id": {"kid": "$kid_id", "bucket": bucket}, "amount": {"$sum": "$delta"}}},
        ], session=tx)
        balances = reconcile(selected, grouped)
        totals = trend(db, kid_id, end, days, session=tx)
        claims = Counter({r["_id"]: r["count"] for r in db.quest_claims.aggregate([
            {"$match": claim_filter}, {"$group": {"_id": "$status", "count": {"$sum": 1}}},
        ], session=tx)})
        delivered = db.redemptions.count_documents(
            {**scope, "status": "approved", "decided_at": within}, session=tx)
    reviewed = claims["approved"] + claims["rejected"]
    return dict(kids=kids, balances=balances, totals=totals, claims=claims, delivered=delivered,
                pass_rate=round(100 * claims["approved"] / reviewed, 1) if reviewed else None)
