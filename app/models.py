"""Domain operations. Everything that touches points goes through here so the
ledger in `transactions` always matches the cached balance on the kid's doc."""

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import re
import secrets

from bson import ObjectId
from bson.errors import InvalidId
from werkzeug.security import check_password_hash, generate_password_hash
from pymongo.errors import DuplicateKeyError

from .services.quests import QuestNoteTooLong, normalize_quest_note

AVATARS = [
    "\U0001f98a", "\U0001f43c", "\U0001f984", "\U0001f42f", "\U0001f438",
    "\U0001f419", "\U0001f996", "\U0001f428", "\U0001f989", "\U0001f41d",
    "\U0001f42c", "\U0001f981", "\U0001f427", "\U0001f430", "\U0001f435",
    "\U0001f994", "\U0001f43b", "\U0001f414", "\U0001f420", "\U0001f9a9",
]

PARENT_AVATARS = [
    "\U0001f9d1", "\U0001f469", "\U0001f468", "\U0001f9d4", "\U0001f475",
    "\U0001f474", "\U0001f478", "\U0001f934", "\U0001f977", "\U0001f9b8",
    "\U0001f9d9", "\U0001f9da", "\U0001f43b", "\U0001f98a", "\U0001f981",
    "\U0001f989", "\U0001f43a", "\U0001f428", "\U0001f996", "\U0001f419",
]

COLORS = [
    ("grape", "#7c4dff"),
    ("bubblegum", "#ff4d94"),
    ("mint", "#12d6a0"),
    ("sky", "#28c8f5"),
    ("sunshine", "#ffb300"),
    ("tangerine", "#ff7043"),
    ("berry", "#e040fb"),
    ("lime", "#8bc34a"),
]

REPEAT_CHOICES = ["daily", "weekly", "once"]

STOCK_PERIODS = ["daily", "weekly", "monthly"]
STOCK_SCOPES = ["child", "family"]

# The first palette restores the original family layout colours.
THEMES = [
    {"key": "questly",    "label": "Questly",    "emoji": "⭐",
     "accent": "#09996d", "blobs": ("#c6f3df", "#ffeac2", "#cfebfa")},
    {"key": "grape",      "label": "Grape",      "emoji": "\U0001f347",
     "accent": "#7c4dff", "blobs": ("#c9b6ff", "#ffc2dd", "#b9f3e4")},
    {"key": "bubblegum",  "label": "Bubblegum",  "emoji": "\U0001f36c",
     "accent": "#ff4d94", "blobs": ("#ffc2dd", "#ffe0b3", "#e6c9ff")},
    {"key": "ocean",      "label": "Ocean",      "emoji": "\U0001f30a",
     "accent": "#0ea5e9", "blobs": ("#a5e8ff", "#b6d8ff", "#bff5e6")},
    {"key": "jungle",     "label": "Jungle",     "emoji": "\U0001f334",
     "accent": "#12b76a", "blobs": ("#bdf0cf", "#e2f5a9", "#a8e6f0")},
    {"key": "sunset",     "label": "Sunset",     "emoji": "\U0001f305",
     "accent": "#f97316", "blobs": ("#ffd6a5", "#ffb3c6", "#ffe9b0")},
    {"key": "space",      "label": "Space",      "emoji": "\U0001f680",
     "accent": "#6366f1", "blobs": ("#c7c9ff", "#d9c2ff", "#a9c7ff")},
    {"key": "dino",       "label": "Dino",       "emoji": "\U0001f996",
     "accent": "#65a30d", "blobs": ("#d9f0a3", "#c7ecc0", "#f2e8a0")},
    {"key": "unicorn",    "label": "Unicorn",    "emoji": "\U0001f984",
     "accent": "#d946ef", "blobs": ("#f5c2ff", "#c2e0ff", "#ffe0f0")},
]

THEMES_BY_KEY = {t["key"]: t for t in THEMES}
DEFAULT_THEME = "questly"


def theme_for(user):
    """A saved member preference also works on a new device."""
    return THEMES_BY_KEY.get((user or {}).get("theme"), THEMES_BY_KEY[DEFAULT_THEME])


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def now():
    return datetime.now(timezone.utc)


def oid(value):
    """Coerce to ObjectId, or None when the value isn't a valid id."""
    if isinstance(value, ObjectId):
        return value
    try:
        return ObjectId(str(value))
    except (InvalidId, TypeError):
        return None


def period_key(repeat, local_now):
    """Which bucket a claim or purchase falls into, in the family's local time."""
    if repeat == "daily":
        return local_now.strftime("%Y-%m-%d")
    if repeat == "weekly":
        year, week, _ = local_now.isocalendar()
        return f"{year}-W{week:02d}"
    if repeat == "monthly":
        return local_now.strftime("%Y-%m")
    return "once"


def period_started(period, local_now):
    """The moment the current period began, as an aware UTC datetime."""
    if period == "daily":
        start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    elif period == "weekly":
        start = (local_now - timedelta(days=local_now.weekday())).replace(
            hour=0, minute=0, second=0, microsecond=0)
    elif period == "monthly":
        start = local_now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    else:
        return None
    return start.astimezone(timezone.utc)


# --------------------------------------------------------------------------
# users
# --------------------------------------------------------------------------

def get_user(db, user_id):
    _id = oid(user_id)
    return db.users.find_one({"_id": _id}) if _id else None


def list_kids(db, *, include_inactive=False):
    query = {"role": "kid"}
    if not include_inactive:
        query["status"] = {"$ne": "inactive"}
    return list(db.users.find(query).sort("name", 1))


def list_parents(db):
    return list(db.users.find({"role": "parent"}).sort("name", 1))


def has_any_parent(db):
    return db.users.count_documents({"role": "parent"}, limit=1) > 0


def valid_parent_username(username):
    return not username or bool(re.fullmatch(r"[a-z0-9_.-]{3,40}", username))


def create_parent(db, name, email, password, username=""):
    doc = {
        "role": "parent",
        "name": name.strip(),
        "email": email.strip().lower(),
        "password_hash": generate_password_hash(password),
        "auth_version": 0,
        "status": "active",
        "locale": "zh_CN",
        "avatar": "\U0001f9d1",
        "created_at": now(),
    }
    if username:
        doc["username"] = username.strip().lower()
    return db.users.insert_one(doc).inserted_id


def create_kid(db, name, avatar, color, pin=None, points=0, actor=None, *, session=None):
    doc = {
        "role": "kid",
        "name": name.strip(),
        "avatar": avatar or AVATARS[0],
        "color": color or COLORS[0][1],
        "pin_hash": generate_password_hash(pin) if pin else None,
        "pin_length": len(pin) if pin else None,
        "points": 0,
        "lifetime_points": 0,
        "locale": "zh_CN",
        "status": "active",
        "created_at": now(),
    }
    from .services.pets import ensure_pet
    from .services.points import apply_points_in_session

    opening = int(points or 0)
    if not 0 <= opening <= 100000:
        raise ValueError("初始积分应在 0 至 100000 之间。")

    def create(session):
        kid_id = db.users.insert_one(doc, session=session).inserted_id
        ensure_pet(db, doc, session=session)
        if opening:
            updated, _ = apply_points_in_session(
                db, session, kid_id, opening, "初始积分", actor, "opening_balance",
                idempotency_key=f"opening:{kid_id}", source_type="opening_balance",
                source_id=kid_id, stamp=doc["created_at"])
            if not updated:
                raise RuntimeError("无法写入期初积分。")
        return kid_id

    if session is not None:
        return create(session)
    with db.client.start_session() as session:
        return session.with_transaction(create)


def verify_parent(db, identity, password):
    identity = identity.strip().lower()
    field = "email" if "@" in identity else "username"
    user = db.users.find_one({"role": "parent", field: identity})
    if user and check_password_hash(user["password_hash"], password):
        return user
    return None


def verify_member_pin(member, pin):
    if member.get("status") == "inactive" or not member.get("pin_hash"):
        return False
    return bool(pin) and check_password_hash(member["pin_hash"], pin)


def check_password(user, password):
    """Is this the user's current password?"""
    if not user or not user.get("password_hash"):
        return False
    return check_password_hash(user["password_hash"], password)


def update_parent(db, parent_id, name=None, email=None, avatar=None, username=None):
    """Update a grown-up's profile. Returns (ok, error_message)."""
    _id = oid(parent_id)
    if not _id:
        return False, "找不到此账户。"

    changes = {}
    unset = {}

    if username is not None:
        username = username.strip().lower()
        if not valid_parent_username(username):
            return False, "用户名须为 3 至 40 位字母、数字、下划线、点或连字符。"
        if username:
            if db.users.find_one({"username": username, "_id": {"$ne": _id}}):
                return False, "此用户名已被使用。"
            changes["username"] = username
        else:
            unset["username"] = ""

    if name is not None:
        name = name.strip()[:40]
        if not name:
            return False, "姓名不能为空。"
        changes["name"] = name

    if email is not None:
        email = email.strip().lower()
        if "@" not in email or len(email) < 5:
            return False, "请输入有效的邮箱地址。"
        clash = db.users.find_one({"email": email, "_id": {"$ne": _id}})
        if clash:
            return False, "此邮箱已被其他账户使用。"
        changes["email"] = email

    if avatar:
        changes["avatar"] = avatar[:8]

    if not changes and not unset:
        return False, "没有需要保存的内容。"

    update = {}
    if changes:
        update["$set"] = changes
    if unset:
        update["$unset"] = unset
    try:
        result = db.users.update_one({"_id": _id, "role": "parent"}, update)
    except DuplicateKeyError:
        return False, "邮箱或用户名已被使用。"
    if not result.matched_count:
        return False, "找不到此账户。"
    return True, None


def set_parent_password(db, parent_id, password):
    """Returns (ok, error_message)."""
    _id = oid(parent_id)
    if not _id:
        return False, "找不到此账户。"
    if len(password or "") < 8:
        return False, "密码至少需要 8 个字符。"
    result = db.users.update_one(
        {"_id": _id, "role": "parent"},
        {"$set": {"password_hash": generate_password_hash(password)},
         "$inc": {"auth_version": 1}},
    )
    if not result.matched_count:
        return False, "找不到此账户。"
    return True, None


def set_member_theme(db, member, theme_key):
    theme = THEMES_BY_KEY.get(theme_key)
    if not theme:
        return False
    changes = {"theme": theme_key}
    if member["role"] == "kid":
        changes["color"] = theme["accent"]
    db.users.update_one({"_id": member["_id"], "role": member["role"]}, {"$set": changes})
    return True


def set_kid_goal(db, kid_id, reward_id):
    """Track a particular reward, or pass None to go back to automatic."""
    db.users.update_one(
        {"_id": oid(kid_id), "role": "kid"},
        {"$set": {"goal_reward_id": oid(reward_id) if reward_id else None,
                  "goal_notified": False},
         "$unset": {"goal_undo": ""}},
    )


def clear_kid_goal(db, kid, expected):
    """Cancel only the displayed goal. A later choice invalidates this undo."""
    chosen = kid.get("goal_reward_id")
    if not chosen or chosen != oid(expected):
        return None
    token = secrets.token_hex(16)
    undo = {"token": token, "reward_id": chosen, "expires": now() + timedelta(minutes=2),
            "notified": kid.get("goal_notified", False)}
    result = db.users.update_one(
        {"_id": kid["_id"], "role": "kid", "goal_reward_id": chosen},
        {"$set": {"goal_reward_id": None, "goal_notified": False, "goal_undo": undo}},
    )
    return token if result.modified_count else None


def restore_kid_goal(db, kid, token):
    undo = kid.get("goal_undo") or {}
    if not token or token != undo.get("token"):
        return "目标已变更或撤销已过期。"
    reward = get_reward(db, undo["reward_id"])
    if not reward or not reward.get("active"):
        return "奖励已下架，无法恢复目标。"
    result = db.users.update_one(
        {"_id": kid["_id"], "role": "kid", "goal_reward_id": None,
         "goal_undo.token": token, "goal_undo.expires": {"$gt": now()}},
        {"$set": {"goal_reward_id": reward["_id"], "goal_notified": undo["notified"]},
         "$unset": {"goal_undo": ""}},
    )
    return None if result.modified_count else "目标已变更或撤销已过期。"


def goal_for(db, kid, rewards):
    """The reward a child is saving for. Their chosen one if it's still in the
    shop, otherwise the cheapest they can't yet afford."""
    chosen_id = kid.get("goal_reward_id")
    if chosen_id:
        for r in rewards:
            if r["_id"] == chosen_id:
                return r, True
    balance = kid.get("points", 0)
    return next((r for r in rewards if r["cost"] > balance), None), False


def set_kid_pin(db, kid_id, pin):
    db.users.update_one(
        {"_id": oid(kid_id)},
        {"$set": {
            "pin_hash": generate_password_hash(pin) if pin else None,
            "pin_length": len(pin) if pin else None,
        },
         "$inc": {"auth_version": 1}},
    )


# --------------------------------------------------------------------------
# points ledger
# --------------------------------------------------------------------------

def adjust_points(db, kid_id, delta, reason, actor, kind="award", *,
                  idempotency_key=None, source_type="manual", source_id=None):
    """Compatibility wrapper for the single transactional points service."""
    from .services.points import adjust_points as apply
    mapped = {"award": "parent_award", "deduct": "parent_deduct"}.get(kind, kind)
    return apply(db, kid_id, delta, reason, actor, kind=mapped,
                 idempotency_key=idempotency_key, source_type=source_type,
                 source_id=source_id)


def history_for(db, kid_id, limit=50):
    _id = oid(kid_id)
    if not _id:
        return []
    return list(
        db.transactions.find({"kid_id": _id}).sort("created_at", -1).limit(limit)
    )


def recent_activity(db, limit=25):
    return list(db.transactions.find().sort("created_at", -1).limit(limit))


# --------------------------------------------------------------------------
# rewards + redemptions
# --------------------------------------------------------------------------

def list_rewards(db, active_only=True):
    query = {"active": True} if active_only else {}
    return list(db.rewards.find(query).sort([("cost", 1), ("title", 1)]))


def get_reward(db, reward_id):
    _id = oid(reward_id)
    return db.rewards.find_one({"_id": _id}) if _id else None


def stock_mode(reward):
    """Normalised stock mode, tolerating rewards created before periodic
    stock existed (they only ever had a plain `stock` number or None)."""
    mode = reward.get("stock_mode")
    if mode in ("unlimited", "fixed", "periodic"):
        return mode
    return "unlimited" if reward.get("stock") is None else "fixed"


def stock_bucket(reward, kid, local_now):
    kind = reward.get("stock_period") or "daily"
    period = period_key(kind, local_now)
    generation = reward.get("stock_generation", 0)
    return {
        "reward_id": reward["_id"],
        "kid_id": kid["_id"] if reward.get("stock_scope") != "family" and kid else None,
        "period": f"{generation}:{period}" if generation else period,
    }


def stock_used(db, reward, kid, local_now, *, session=None):
    """Read the same inventory bucket the checkout transaction reserves."""
    bucket = stock_bucket(reward, kid, local_now)
    counter = db.stock_usage.find_one(bucket, {"used": 1}, session=session)
    if counter is not None:
        return max(0, int(counter.get("used", 0)))
    # A missing counter can be rebuilt from orders that explicitly retained
    # this reservation, without guessing how an older order was fulfilled.
    return db.redemptions.count_documents({
        "reward_id": reward["_id"],
        "stock_reservation.kid_id": bucket["kid_id"],
        "stock_reservation.period": bucket["period"],
        "status": {"$in": ["pending", "approved"]},
    }, session=session)


def stock_left(db, reward, kid, local_now):
    """How many are still available, or None when unlimited."""
    mode = stock_mode(reward)
    if mode == "unlimited":
        return None
    if mode == "fixed":
        return max(0, int(reward.get("stock") or 0))
    limit = int(reward.get("stock_limit") or 0)
    return max(0, limit - stock_used(db, reward, kid, local_now))


def stock_label(reward):
    """Human wording for the shop and admin lists."""
    mode = stock_mode(reward)
    if mode == "unlimited":
        return None
    if mode == "fixed":
        return f"剩余 {int(reward.get('stock') or 0)} 件"
    per = {"daily": "每天", "weekly": "每周", "monthly": "每月"}.get(
        reward.get("stock_period", "daily"), "每天")
    who = "每个孩子" if reward.get("stock_scope", "child") == "child" else "全家共享"
    return f"{per} {int(reward.get('stock_limit') or 0)} 件，{who}"


def _periodic_usage(db, rewards, kid, local_now):
    """Use counters first, then reconstruct only missing buckets in one aggregate."""
    buckets = {r["_id"]: stock_bucket(r, kid, local_now)
               for r in rewards if stock_mode(r) == "periodic"}
    if not buckets:
        return {}
    usage = {row["reward_id"]: max(0, int(row.get("used", 0)))
             for row in db.stock_usage.find({"$or": list(buckets.values())}, {"reward_id": 1, "used": 1})}
    missing = [{"reward_id": rid, "stock_reservation.kid_id": bucket["kid_id"],
                "stock_reservation.period": bucket["period"]}
               for rid, bucket in buckets.items() if rid not in usage]
    if missing:
        totals = db.redemptions.aggregate([
            {"$match": {"$or": missing, "status": {"$in": ["pending", "approved"]}}},
            {"$group": {"_id": "$reward_id", "used": {"$sum": 1}}},
        ])
        usage.update({row["_id"]: row["used"] for row in totals})
    return usage


def annotate_rewards(db, rewards, kid, local_now):
    """Compute stock and the estimated HP cost once per reward list."""
    from .services.pets import pet_overview, redemption_hp_cost
    pet, rules = pet_overview(db, kid["_id"])
    rewards = list(rewards)
    usage = _periodic_usage(db, rewards, kid, local_now)
    out = []
    for r in rewards:
        r = dict(r)
        r["hp_cost"] = redemption_hp_cost(r["cost"], pet, rules)
        if pet and rules["enabled"] and "redeem" in rules["apply_kinds"]:
            r["hp_before"] = pet["hp"]
        if stock_mode(r) == "periodic":
            r["left"] = max(0, int(r.get("stock_limit") or 0) - usage.get(r["_id"], 0))
        else:
            r["left"] = stock_left(db, r, kid, local_now)
        r["stock_text"] = stock_label(r)
        r["sold_out"] = r["left"] is not None and r["left"] <= 0
        out.append(r)
    return out


def redeem(db, kid, reward, local_now=None, idempotency_key=None, *, quoted_cost=None):
    from .services.redemptions import redeem as apply
    return apply(db, kid, reward, local_now, idempotency_key, quoted_cost=quoted_cost)


def _periodic_sold_out(reward):
    per = {"daily": "今天", "weekly": "本周", "monthly": "本月"}.get(
        reward.get("stock_period", "daily"), "当前")
    if reward.get("stock_scope", "child") == "family":
        return f"{per}的库存已被兑换完。"
    return f"你已用完{per}的兑换额度，请稍后再来。"


def decide_redemption(db, redemption_id, approve, actor, *, quoted_refund=None):
    from .services.redemptions import decide_redemption as apply
    return apply(db, redemption_id, approve, actor, quoted_refund=quoted_refund)


def pending_redemptions(db, *, kid_id=None):
    from .services.redemptions import display_redemptions
    query = {"status": "pending"}
    if kid_id is not None:
        query["kid_id"] = kid_id
    return display_redemptions(db, db.redemptions.find(query).sort("created_at", 1))


def redemptions_for(db, kid_id, limit=30):
    _id = oid(kid_id)
    if not _id:
        return []
    from .services.redemptions import display_redemptions
    return display_redemptions(db, db.redemptions.find({"kid_id": _id}).sort("created_at", -1).limit(limit))


# --------------------------------------------------------------------------
# quests
# --------------------------------------------------------------------------

def list_quests(db, active_only=True):
    query = {"active": True} if active_only else {}
    return list(db.quests.find(query).sort([("title", 1)]))


def get_quest(db, quest_id):
    _id = oid(quest_id)
    return db.quests.find_one({"_id": _id}) if _id else None


def parse_subtasks(raw, existing=None):
    """Turn one-per-line text into subtask records. Ids are preserved for
    lines that haven't changed, so ticking survives an edit to the wording of
    a *different* step."""
    import uuid
    by_text = {t.get("text"): t.get("id") for t in (existing or [])}
    out, seen = [], set()
    for line in (raw or "").splitlines():
        text = line.strip()[:120]
        if not text or text in seen:
            continue
        seen.add(text)
        out.append({"id": by_text.get(text) or uuid.uuid4().hex[:8], "text": text})
        if len(out) >= 12:
            break
    return out


def _progress_scope(quest, kid, key):
    return {"quest_id": quest["_id"], "kid_id": kid["_id"], "period": key}


def _progress_version(kid, period, progress):
    revision = progress.get("revision") or progress.get("_id") or "-"
    return f"{period}:{kid.get('quest_claim_revision', 0)}:{revision}"


def _step_update(subtask_id, completed):
    operation = "$addToSet" if completed else "$pull"
    return {operation: {"done": subtask_id}, "$set": {"updated_at": now(), "revision": ObjectId()}}


def quest_progress(db, quest, kid, key):
    """Which subtasks this child has ticked for this period."""
    doc = db.quest_progress.find_one(_progress_scope(quest, kid, key))
    return set((doc or {}).get("done", []))


def toggle_subtask(db, quest, kid, key, subtask_id, *, completed=None):
    """Set an explicit step state, or toggle for forms without a target state."""
    valid = {t["id"] for t in quest.get("subtasks") or []}
    if subtask_id not in valid:
        return quest_progress(db, quest, kid, key)

    if completed is None:
        completed = subtask_id not in quest_progress(db, quest, kid, key)
    scope = _progress_scope(quest, kid, key)
    update = _step_update(subtask_id, completed)
    try:
        db.quest_progress.update_one(scope, update, upsert=completed)
    except DuplicateKeyError:
        db.quest_progress.update_one(scope, update)
    return quest_progress(db, quest, kid, key)


def update_quest_step(db, quest, kid, local_now, step_id, completed, expected_version):
    """Compare the period and revision before modifying a step from the API."""
    def commit(session):
        current = db.quests.find_one({"_id": quest["_id"], "active": True}, session=session)
        if not current:
            return None
        assigned = current.get("assigned_to") or []
        if ((assigned and kid["_id"] not in assigned)
                or not any(step["id"] == step_id for step in current.get("subtasks") or [])):
            return None
        # Claim submission locks the same child before clearing completed steps.
        member = db.users.find_one_and_update(
            {"_id": kid["_id"], "role": "kid", "status": {"$ne": "inactive"}},
            {"$inc": {"step_write_revision": 1}}, session=session)
        if not member:
            return None
        period = period_key(current.get("repeat", "daily"), local_now)
        scope = _progress_scope(current, member, period)
        progress = db.quest_progress.find_one(scope, session=session) or {}
        version = _progress_version(member, period, progress)
        done = set(progress.get("done", []))
        if version != expected_version:
            return {"conflict": True}
        if (step_id in done) != completed:
            update = _step_update(step_id, completed)
            db.quest_progress.update_one(scope, update, upsert=completed, session=session)
            progress = db.quest_progress.find_one(scope, session=session) or {}
            version = _progress_version(member, period, progress)
            done = progress.get("done", [])
        return {"conflict": False, "revision": version, "done": done}

    try:
        with db.client.start_session() as session:
            return session.with_transaction(commit)
    except DuplicateKeyError:
        # A regular page can create progress while the API is making its first write.
        return {"conflict": True}


def clear_progress(db, quest, kid, key, *, session=None):
    db.quest_progress.delete_one(
        {"quest_id": quest["_id"], "kid_id": kid["_id"], "period": key},
        session=session)


def quest_times(quest):
    """How many times this quest can be done in one period."""
    return max(1, int(quest.get("times_per_period") or 1))


def quests_for_kid(db, kid, local_now):
    """Active quests assigned to this kid, annotated with how many times
    they've done it this period and whether another go is available."""
    return quests_for_children(db, [kid], list_quests(db), local_now)[kid["_id"]]


def quests_for_children(db, kids, quests, local_now):
    """Read progress for the selected children in two queries, even for shared tasks."""
    periods = defaultdict(list)
    step_periods = defaultdict(list)
    grouped = {kid["_id"]: [] for kid in kids}
    for quest in quests:
        if not quest.get("active"):
            continue
        assigned = quest.get("assigned_to")
        targets = [kid for kid in kids if not assigned or kid["_id"] in assigned]
        if not targets:
            continue
        key = period_key(quest.get("repeat", "daily"), local_now)
        periods[key].append(quest["_id"])
        if quest.get("subtasks"):
            step_periods[key].append(quest["_id"])
        for kid in targets:
            grouped[kid["_id"]].append(dict(quest, period=key))
    if not periods:
        return grouped

    def scope(groups):
        return {"kid_id": {"$in": list(grouped)}, "$or": [
            {"period": key, "quest_id": {"$in": ids}} for key, ids in groups.items()
        ]}

    counts = Counter(((row["kid_id"], row["quest_id"]), row["status"]) for row in db.quest_claims.find(
        {**scope(periods), "status": {"$in": ["pending", "approved"]}},
        {"kid_id": 1, "quest_id": 1, "status": 1, "_id": 0},
    ))
    progress_by_quest = {(row["kid_id"], row["quest_id"]): row for row in db.quest_progress.find(
        scope(step_periods), {"kid_id": 1, "quest_id": 1, "done": 1, "revision": 1},
    )} if step_periods else {}
    for kid in kids:
        for quest in grouped[kid["_id"]]:
            pair = (kid["_id"], quest["_id"])
            key = quest["period"]
            limit = quest_times(quest)
            approved = counts[pair, "approved"]
            pending = counts[pair, "pending"]
            subtasks = quest.get("subtasks") or []
            progress = progress_by_quest.get(pair, {})
            ticked = {step["id"] for step in subtasks} & set(progress.get("done", []))
            quest["ticked"] = ticked
            quest["progress_version"] = _progress_version(kid, key, progress)
            quest["steps_done"] = len(ticked)
            quest["steps_total"] = len(subtasks)
            quest["steps_left"] = max(0, len(subtasks) - len(ticked))
            quest["limit"] = limit
            quest["done_count"] = approved
            quest["pending_count"] = pending
            quest["used"] = approved + pending
            if quest["used"] < limit:
                quest["state"] = "open"
            elif pending:
                quest["state"] = "pending"
            else:
                quest["state"] = "done"
    return grouped


def claim_quest(db, quest, kid, local_now, idempotency_key=None, *, submit_note="",
                parent=None, expected_period=None):
    """Reserve an occurrence and reset its completed steps in one transaction."""
    try:
        submit_note = normalize_quest_note(submit_note)
    except QuestNoteTooLong as error:
        return None, str(error)

    quest_id, kid_id = quest["_id"], kid["_id"]

    def replay(prior):
        if (prior["quest_id"] != quest_id or prior["kid_id"] != kid_id
                or prior.get("submitted_by_parent_id") != (parent["_id"] if parent else None)
                or (prior.get("submit_note") or "") != submit_note):
            return None, "提交记录不匹配，请刷新后重试。"
        return dict(prior, replayed=True), None

    def submit(session):
        if idempotency_key:
            prior = db.quest_claims.find_one({"idempotency_key": idempotency_key}, session=session)
            if prior:
                return replay(prior)

        current = db.quests.find_one({"_id": quest_id, "active": True}, session=session)
        if not current:
            return None, "该任务已下架。"
        assigned = current.get("assigned_to") or []
        if assigned and kid_id not in assigned:
            return None, "该任务未分配给你。"

        period = period_key(current.get("repeat", "daily"), local_now)
        limit = quest_times(current)
        scope = {"quest_id": quest_id, "kid_id": kid_id, "period": period}
        if parent:
            if expected_period != period:
                return None, "任务周期已变化，请刷新后重试。"
            if db.quest_claims.find_one({**scope, "status": "pending"}, session=session):
                return None, "该任务已有待审核申请。"
        used = db.quest_claims.count_documents(
            {**scope, "status": {"$in": ["pending", "approved"]}}, session=session)
        if used >= limit:
            return None, _quest_all_done(current, limit)

        subtasks = current.get("subtasks") or []
        required = {step["id"] for step in subtasks}
        if required:
            progress = db.quest_progress.find_one(scope, session=session) or {}
            left = len(required.difference(progress.get("done", [])))
            if left:
                return None, f"还差 {left} 项步骤，完成后才能提交任务。"

        # Competing submissions write the same child document. A write
        # conflict retries the entire transaction, including the limit check.
        active_kid = db.users.find_one_and_update(
            {"_id": kid_id, "role": "kid", "status": {"$ne": "inactive"}},
            {"$inc": {"quest_claim_revision": 1}}, session=session)
        if not active_kid:
            return None, "此儿童账号已停用。"

        highest = db.quest_claims.find_one(
            scope, sort=[("seq", -1)], projection={"seq": 1}, session=session)
        claim = {
            **scope,
            "seq": int(highest.get("seq") or 0) + 1 if highest else 0,
            "kid_name": active_kid["name"],
            "kid_avatar": active_kid.get("avatar"),
            "quest_title": current["title"],
            "quest_emoji": current.get("emoji", "✅"),
            "points": int(current["points"]),
            "submitted_steps": [step["text"] for step in subtasks],
            "submit_note": submit_note,
            "status": "pending",
            "idempotency_key": idempotency_key,
            "created_at": now(),
            "decided_at": None,
            "decided_by": None,
        }
        if parent:
            claim.update(submitted_by_parent_id=parent["_id"], submitted_by_parent_name=parent["name"])
        db.quest_claims.insert_one(claim, session=session)
        if required:
            clear_progress(db, current, active_kid, period, session=session)
        return claim, None

    try:
        with db.client.start_session() as session:
            return session.with_transaction(submit)
    except DuplicateKeyError:
        if idempotency_key:
            prior = db.quest_claims.find_one({"idempotency_key": idempotency_key})
            if prior:
                return replay(prior)
        raise


def _quest_all_done(quest, limit):
    per = {"daily": "今天", "weekly": "本周"}.get(
        quest.get("repeat", "daily"), "此前")
    if limit == 1:
        return "你已经提交过这个任务了。"
    return f"这个任务{per}最多可完成 {limit} 次。"


def decide_quest_claim(db, claim_id, approve, actor, *, review_note=""):
    from .services.quests import decide_quest_claim as apply
    return apply(db, claim_id, approve, actor, review_note=review_note)


def pending_claims(db, *, kid_id=None):
    query = {"status": "pending"}
    if kid_id is not None:
        query["kid_id"] = kid_id
    return list(db.quest_claims.find(query).sort("created_at", 1))


def pending_count(db):
    return (
        db.redemptions.count_documents({"status": "pending"})
        + db.quest_claims.count_documents({"status": "pending"})
    )
