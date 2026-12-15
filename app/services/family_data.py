"""Structured, family-scoped views of the five user-facing datasets."""

from datetime import timezone

from .ledger import KINDS, OTHER


TABLES = {
    "children": ("孩子", ("编号", "名称", "头像", "宠物名称", "生命值", "可用积分", "已停用")),
    "tasks": ("任务", ("编号", "名称", "图标", "积分", "周期", "孩子编号", "已启用")),
    "rewards": ("奖励", ("编号", "名称", "图标", "积分", "已启用")),
    "applications": ("申请", ("编号", "孩子编号", "类别", "名称", "图标", "积分", "关联编号", "状态", "时间", "申请说明")),
    "ledger": ("积分流水", ("编号", "孩子编号", "名称", "类型", "积分变动", "可用积分",
                           "生命值", "生命值变动", "时间", "关联编号")),
}
CYCLES = {"daily": "每天", "weekly": "每周", "monthly": "每月", "once": "一次"}
SOURCES = {
    "children": ("users", {"role": "kid"}, ("name", 1), ("name", "avatar", "points", "status")),
    "tasks": ("quests", {}, ("title", 1), ("title", "emoji", "points", "repeat", "assigned_to", "active")),
    "rewards": ("rewards", {}, ("title", 1), ("title", "emoji", "cost", "active")),
    "ledger": ("transactions", {}, ("created_at", -1),
               ("kid_id", "reason", "kind", "delta", "balance_after", "pet_effect", "created_at", "source_id")),
}


def table_count(db, table):
    if table == "applications":
        return db.quest_claims.count_documents({}) + db.redemptions.count_documents({})
    collection, query, _, _ = SOURCES[table]
    return db[collection].count_documents(query)


def _applications(db, offset, limit, session):
    def projection(kind, prefix, points):
        return {
            "kind": {"$literal": kind}, "title": f"${prefix}_title", "emoji": f"${prefix}_emoji",
            "points": f"${points}", "source_id": f"${prefix}_id", "kid_id": 1, "status": 1,
            "created_at": 1, "submit_note": 1,
        }

    pipeline = [
        {"$project": projection("任务", "quest", "points")},
        {"$unionWith": {"coll": "redemptions", "pipeline": [{"$project": projection("兑换", "reward", "cost")}]}},
        {"$sort": {"created_at": -1, "_id": -1}},
        {"$skip": offset},
    ]
    if limit:
        pipeline.append({"$limit": limit})
    return db.quest_claims.aggregate(pipeline, allowDiskUse=True, session=session)


def _flag(value):
    return "是" if value else "否"


def _identifier(value):
    return str(value) if value is not None else ""


def _local_time(value, tz):
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(tz).strftime("%Y-%m-%d %H:%M:%S")


def table_rows(db, table, tz, *, offset=0, limit=0, session=None):
    if table == "applications":
        for row in _applications(db, offset, limit, session):
            status = {"pending": "待审核", "approved": "已通过", "rejected": "已驳回"}.get(row.get("status"), "")
            yield (_identifier(row["_id"]), _identifier(row.get("kid_id")), row["kind"], row.get("title", ""),
                   row.get("emoji", ""), row.get("points"), _identifier(row.get("source_id")), status,
                   _local_time(row.get("created_at"), tz), row.get("submit_note", ""))
        return

    collection, query, sort, fields = SOURCES[table]
    cursor = db[collection].find(query, {field: 1 for field in fields}, session=session)
    cursor = cursor.sort([sort, ("_id", sort[1])]).skip(offset).limit(limit)
    pets = {}
    if table == "children":
        current = db.pets.find({"is_active": True}, {"kid_id": 1, "name": 1, "hp": 1}, session=session)
        pets = {pet["kid_id"]: pet for pet in current}

    for row in cursor:
        row_id = _identifier(row["_id"])
        if table == "children":
            pet = pets.get(row["_id"], {})
            yield (row_id, row.get("name", ""), row.get("avatar", ""), pet.get("name", ""), pet.get("hp"),
                   row.get("points", 0), _flag(row.get("status") == "inactive"))
        elif table == "tasks":
            yield (row_id, row.get("title", ""), row.get("emoji", ""), row.get("points"),
                   CYCLES.get(row.get("repeat") or "daily", ""),
                   "、".join(map(str, row.get("assigned_to") or [])), _flag(row.get("active", True)))
        elif table == "rewards":
            yield (row_id, row.get("title", ""), row.get("emoji", ""), row.get("cost"),
                   _flag(row.get("active", True)))
        else:
            pet_effect = row.get("pet_effect") or {}
            yield (row_id, _identifier(row.get("kid_id")), row.get("reason", ""), KINDS.get(row.get("kind"), OTHER),
                   row.get("delta"), row.get("balance_after"), pet_effect.get("hp_after"),
                   pet_effect.get("applied_hp_delta"), _local_time(row.get("created_at"), tz),
                   _identifier(row.get("source_id")))
