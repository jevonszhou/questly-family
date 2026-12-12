import unittest
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

from bson import ObjectId
from flask import g

from app import create_app
from app.models import toggle_subtask
from app.services.quests import decide_quest_claim


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.db = MagicMock()
        self.kid = {"_id": ObjectId(), "role": "kid", "name": "小禾", "points": 80}
        self.parent = {"_id": ObjectId(), "role": "parent", "name": "大禾"}
        self.family = ObjectId()
        self.user = self.parent

        def identity():
            g.user = self.user
            g.family_id = self.family
            g.membership = {"role": "owner", "user_id": self.parent["_id"]}
            g.account_session = {"_id": "test-session"}
            g.is_family_parent = self.user == self.parent

        for target in ("app.get_db", "app.views.parent.get_db", "app.views.kid.get_db"):
            self.enterContext(patch(target, return_value=self.db))
        self.db.family_settings.find_one.return_value = {"family_name": "小禾之家"}
        self.db.notifications.count_documents.return_value = 0
        self.db.redemptions.count_documents.return_value = 0
        self.db.quest_claims.count_documents.return_value = 0
        with patch("app.load_access", identity):
            self.app = create_app({"TESTING": True, "SECRET_KEY": "test"})
        self.addCleanup(self.app.extensions["mongo_client"].close)
        self.client = self.app.test_client()
        self.claim = {"_id": ObjectId(), "kid_id": self.kid["_id"], "kid_name": "小禾",
                      "quest_title": "阅读", "points": 10, "status": "pending",
                      "created_at": datetime.now(timezone.utc), "submit_note": "<b>读完了</b>"}

    def test_approval_note_is_escaped_and_route_rejects_missing_decision(self):
        with patch("app.views.parent.pending_claims", return_value=[self.claim]):
            page = self.client.get("/parent/approvals").get_data(as_text=True)
        self.assertIn("&lt;b&gt;读完了&lt;/b&gt;", page)
        self.assertIn('name="review_note"', page)
        with self.client.session_transaction() as state:
            data = {"_csrf": state["_csrf"], "review_note": "再读一次"}
        url = "/parent/approvals/quest/" + str(self.claim["_id"])
        with patch("app.views.parent.decide_quest_claim", return_value=None) as decide:
            self.assertEqual(self.client.post(url, data=data).status_code, 400)
            decide.assert_not_called()
            response = self.client.post(url, data=dict(data, decision="reject"))
            self.assertEqual(response.status_code, 302)
            self.assertEqual(decide.call_args.kwargs["review_note"], "再读一次")

    def test_rejection_records_feedback_and_creates_no_credit(self):
        session = self.db.client.start_session.return_value.__enter__.return_value
        session.with_transaction.side_effect = lambda callback: callback(session)
        claims = self.db.quest_claims
        claims.find_one_and_update.return_value = dict(self.claim, review_note="再读一次")
        decide_quest_claim(self.db, self.claim["_id"], False, self.parent, " 再读一次 ")
        self.assertEqual(claims.find_one_and_update.call_args.args[1]["$set"]["review_note"],
                         "再读一次")
        self.assertEqual(self.db.notifications.insert_one.call_args.args[0]["body"], "再读一次")
        self.db.transactions.insert_one.assert_not_called()

    def test_repeated_step_request_sets_same_target(self):
        quest = {"_id": ObjectId(), "subtasks": [{"id": "a"}]}
        self.db.quest_progress.find_one.return_value = {"done": ["a"]}
        toggle_subtask(self.db, quest, self.kid, "once", "a", completed=True)
        self.assertIn("$addToSet", self.db.quest_progress.update_one.call_args.args[1])

    def test_kid_history_only_loads_own_claims(self):
        self.user = self.kid
        self.db.quest_claims.find.return_value.sort.return_value.limit.return_value = [
            dict(self.claim, status="rejected", review_note="再读一次")]
        page = self.client.get("/me/stuff").get_data(as_text=True)
        self.db.quest_claims.find.assert_called_once_with({"kid_id": self.kid["_id"]})
        self.assertIn("再读一次", page)
        self.assertIn("已退回", page)
