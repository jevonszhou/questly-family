import unittest
from unittest.mock import Mock

from app.notify import notify, unread_count, mark_all_read


class InboxTest(unittest.TestCase):
    def test_inbox_ignores_previously_saved_channels(self):
        db = Mock()
        member = {"_id": "member", "role": "parent", "channels": [{"type": "webhook"}]}
        item = notify(db, member, "approval_waiting", "Review", "Task")
        db.notifications.insert_one.assert_called_once_with(item)
        self.assertFalse(item["read"])
        self.assertNotIn("channels", item)
        unread_count(db, "member")
        db.notifications.count_documents.assert_called_once_with({"user_id": "member", "read": False})
        mark_all_read(db, "member")
        db.notifications.update_many.assert_called_once_with({"user_id": "member", "read": False},
                                                              {"$set": {"read": True}})

    def test_unknown_event_is_rejected(self):
        with self.assertRaises(ValueError):
            notify(Mock(), "member", "unknown", "Title", "Text")
