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


def notify(db, user, event, title, body, url=None):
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
    db.notifications.insert_one(doc)
    return doc


def notify_many(db, users, event, title, body, url=None):
    for user in users:
        notify(db, user, event, title, body, url)


# ---------------------------------------------------------------------------
# reading
# ---------------------------------------------------------------------------

def unread_count(db, user_id):
    return db.notifications.count_documents({"user_id": user_id, "read": False})


def recent(db, user_id, limit=50):
    return list(db.notifications.find({"user_id": user_id})
                .sort("created_at", -1).limit(limit))


def mark_all_read(db, user_id):
    db.notifications.update_many({"user_id": user_id, "read": False},
                                 {"$set": {"read": True}})
