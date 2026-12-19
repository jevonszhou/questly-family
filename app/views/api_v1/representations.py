"""Explicit API fields shared by list and receipt responses."""

from datetime import date, datetime, timezone

from bson import ObjectId


def json_value(value):
    if isinstance(value, ObjectId):
        return str(value)
    if isinstance(value, datetime):
        return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return value


def fields(row, *names):
    return {name: json_value(row.get(name)) for name in names}


def member(row):
    return {"id": str(row["_id"]), **fields(row, "name", "avatar", "role", "points", "lifetime_points")}


def task(row):
    return {"id": str(row["_id"]), **fields(row, "title", "emoji", "points", "period", "state",
            "limit", "pending_count", "done_count", "progress_version"),
            "steps": [{**fields(step, "id", "text"), "completed": step["id"] in row["ticked"]}
                      for step in row.get("subtasks") or []]}


def reward(row):
    return {"id": str(row["_id"]), **fields(row, "title", "emoji", "cost", "left", "sold_out")}


def claim(row):
    return {
        "id": str(row["_id"]), **fields(row, "kid_id", "quest_id", "quest_title", "points", "period",
                                       "status", "created_at", "decided_at", "transaction_id"),
        "submit_note": row.get("submit_note") or "",
        "review_note": row.get("review_note") or "",
        "submitted_steps": row.get("submitted_steps") or [],
    }


def redemption(row):
    return {"id": str(row["_id"]), **fields(row, "kid_id", "reward_id", "reward_title", "cost",
                                            "status", "created_at", "decided_at", "debit_transaction_id",
                                            "refund_transaction_id", "refund_amount", "charged_points")}


def ledger(row):
    return {
        "id": str(row["_id"]),
        **fields(row, "kid_id", "kind", "delta", "reason", "balance_before", "balance_after",
                 "actor_name", "created_at", "source_id", "source_type"),
        "pet_effect": fields(row.get("pet_effect") or {}, "hp_before", "hp_after", "applied_hp_delta"),
    }


def pet_event(row):
    return {"id": str(row["_id"]), **fields(row, "pet_id", "event_type", "reason", "requested_hp_delta",
                                            "applied_hp_delta", "hp_before", "hp_after", "created_at",
                                            "transaction_id")}
