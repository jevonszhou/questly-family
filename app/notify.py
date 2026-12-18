"""Family-scoped in-app notifications."""

from datetime import datetime, timezone


EVENTS = {
    # for children
    "shop_new":          {"who": "kid",    "label": "Something new in the shop", "icon": "\U0001f6cd️"},
    "points_awarded":    {"who": "kid",    "label": "I get points",              "icon": "⭐"},
    "purchase_approved": {"who": "kid",    "label": "My reward is ready",        "icon": "\U0001f389"},
    "purchase_rejected": {"who": "kid",    "label": "A purchase was turned down","icon": "↩️"},
    "quest_approved":    {"who": "kid",    "label": "A quest was approved",      "icon": "✅"},
    "quest_rejected":    {"who": "kid",    "label": "A quest was sent back",     "icon": "\U0001f504"},
    "goal_reached":      {"who": "kid",    "label": "I can afford what I'm saving for", "icon": "\U0001f3af"},
    # for grown-ups
    "approval_waiting":  {"who": "parent", "label": "Something needs approving", "icon": "⏳"},
}


def compose(*lines):
    return "\n".join(str(line) for line in lines if line)


def notify(db, user, event, title, body, url=None, *, claim_id=None, redemption_id=None):
    """Record a notification for a user document or ID within the current family."""
    if event not in EVENTS:
        raise ValueError(f"unknown event {event!r}")

    if not isinstance(user, dict):
        user = db.users.find_one({"_id": user})
    if not user:
        return None

    doc = {
        "user_id": user["_id"],
        "event": event,
        "title": title,
        "body": body,
        "url": url,
        "read": False,
        "created_at": datetime.now(timezone.utc),
    }
    if claim_id:
        doc["claim_id"] = claim_id
    if redemption_id:
        doc["redemption_id"] = redemption_id
    db.notifications.insert_one(doc)
    return doc


def notify_many(db, users, event, title, body, url=None, *, claim_id=None, redemption_id=None):
    for user in users:
        notify(db, user, event, title, body, url, claim_id=claim_id, redemption_id=redemption_id)


# ---------------------------------------------------------------------------
# reading
# ---------------------------------------------------------------------------

def unread_count(db, user_id):
    return db.notifications.count_documents({"user_id": user_id, "read": False})


def news_page(db, user_id, *, cursor=None, newer=False, limit=50):
    """Use the same timestamp and ID ordering in both directions, even on ties."""
    query = {"user_id": user_id}
    if cursor is not None:
        anchor = db.notifications.find_one({**query, "_id": cursor}, {"created_at": 1})
        if not anchor:
            return None
        op = "$gt" if newer else "$lt"
        query["$or"] = [
            {"created_at": {op: anchor["created_at"]}},
            {"created_at": anchor["created_at"], "_id": {op: cursor}},
        ]
    direction = 1 if newer else -1
    batch = list(db.notifications.find(query).sort(
        [("created_at", direction), ("_id", direction)]
    ).limit(limit + 1))
    items = batch[:limit]
    if newer:
        items.reverse()
    has_more = len(batch) > limit
    return items, (has_more if newer else cursor is not None), (newer or has_more)


def mark_read(db, user_id, items):
    # Never include the lookahead record or a notification delivered after the query.
    ids = [item["_id"] for item in items if not item.get("read")]
    if ids:
        db.notifications.update_many({"user_id": user_id, "_id": {"$in": ids}, "read": False},
                                     {"$set": {"read": True}})


def mark_all_read(db, user_id):
    db.notifications.update_many({"user_id": user_id, "read": False},
                                 {"$set": {"read": True}})
