"""Unit checks and optional isolated Mongo replica-set concurrency tests."""
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Barrier
from unittest.mock import MagicMock
from uuid import uuid4

from bson import ObjectId
from pymongo import MongoClient
from pymongo.errors import DuplicateKeyError

from app.db import ensure_indexes
from app.services.points import adjust_points, apply_points_in_session
from app.services.quests import submit_claim, decide_quest_claim
from app.services.redemptions import redeem, decide_redemption


def transaction_double():
    db = MagicMock()
    session = db.client.start_session.return_value.__enter__.return_value
    session.with_transaction.side_effect = lambda callback: callback(session)
    return db


class ConsistencyTests(unittest.TestCase):
    def setUp(self):
        self.db = transaction_double()
        self.kid = ObjectId()
        self.actor = {"_id": ObjectId(), "name": "家长"}
        self.quest = {"_id": ObjectId(), "points": 10, "title": "阅读"}
        self.db.users.find_one.return_value = {"_id": self.kid, "name": "小禾"}
        self.db.quests.find_one.return_value = self.quest
        self.db.quest_claims.find_one.return_value = None
        self.db.quest_claims.count_documents.return_value = 0
        self.now = datetime.now(timezone.utc)

    def submit(self):
        return submit_claim(self.db, self.quest["_id"], self.kid, self.now, "request1")

    def test_duplicate_sequence_rechecks_quota(self):
        claims = self.db.quest_claims
        claims.count_documents.side_effect = [0, 1]
        claims.insert_one.side_effect = DuplicateKeyError("sequence")
        result, error = self.submit()
        self.assertIsNone(result)
        self.assertIn("已经提交", error)
        self.assertEqual(claims.insert_one.call_count, 1)
        self.db.quest_progress.delete_one.assert_not_called()

    def test_edited_steps_require_current_ids(self):
        self.quest["subtasks"] = [{"id": "new"}]
        self.db.quest_progress.find_one.return_value = {"done": ["removed"]}
        self.assertIn("还差 1", self.submit()[1])
        self.db.quest_claims.insert_one.assert_not_called()

    def test_stale_assignment_is_rejected(self):
        self.quest["assigned_to"] = [ObjectId()]
        self.assertIn("未分配", self.submit()[1])
        self.db.quest_claims.insert_one.assert_not_called()

    def test_repeated_adjustment_must_match_account_actor_amount_and_reason(self):
        self.db.transactions.find_one.return_value = {
            "kid_id": self.kid, "actor_id": self.actor["_id"], "kind": "parent_award",
            "source_type": "manual", "reason": "运动", "delta": 10}
        def award(kid, n, reason, actor):
            return adjust_points(self.db, kid, n, reason, actor, idempotency_key="same")
        self.assertTrue(award(self.kid, 10, "运动", self.actor)[1]["replayed"])
        for args in [(ObjectId(), 10, "运动", self.actor), (self.kid, 11, "运动", self.actor),
                     (self.kid, 10, "阅读", self.actor), (self.kid, 10, "运动", {})]:
            self.assertEqual(award(*args), (None, None))
        self.db.users.find_one_and_update.assert_not_called()

    def test_inactive_filter_allows_refunds_only(self):
        self.db.transactions.find_one.return_value = None
        self.db.users.find_one_and_update.return_value = None
        for kind in ("quest", "parent_award", "redeem", "refund"):
            apply_points_in_session(self.db, None, self.kid, 1, "测试", self.actor, kind,
                                    idempotency_key="test", source_type="test")
            query = self.db.users.find_one_and_update.call_args.args[0]
            self.assertEqual("status" in query, kind != "refund")

    def test_changed_price_does_not_reserve_stock(self):
        reward = {"_id": ObjectId(), "cost": 30}
        self.db.redemptions.find_one.return_value = None
        self.db.rewards.find_one.return_value = dict(reward, cost=50, stock=1)
        self.assertIn("价格", redeem(self.db, {"_id": self.kid}, reward)[1])
        self.db.rewards.update_one.assert_not_called()

    def test_periodic_refund_after_stock_mode_change(self):
        reservation = {"period": "2026-W01", "kid_id": self.kid, "reward_id": ObjectId()}
        self.db.redemptions.find_one_and_update.return_value = {
            "_id": ObjectId(), "kid_id": self.kid, "cost": 10, "reward_title": "绘本",
            "reward_id": reservation["reward_id"], "stock_reservation": reservation,
            "stock_mode_at_purchase": "periodic"}
        self.db.rewards.find_one.return_value = {"stock_mode": "fixed", "stock": 4}
        self.db.transactions.find_one.return_value = None
        self.db.users.find_one_and_update.return_value = {"_id": self.kid, "points": 30}
        decide_redemption(self.db, ObjectId(), False, self.actor)
        self.db.rewards.update_one.assert_not_called()
        self.assertEqual(self.db.stock_usage.update_one.call_args.args,
                         (reservation, {"$inc": {"used": -1}}))


@unittest.skipUnless(os.getenv("QUESTLY_TEST_MONGO_URI"), "requires isolated replica set")
class ConcurrentClaims(unittest.TestCase):
    def setUp(self):
        client = MongoClient(os.environ["QUESTLY_TEST_MONGO_URI"], serverSelectionTimeoutMS=5000)
        self.addCleanup(client.close)
        self.db = client["questly_test_" + uuid4().hex]
        self.addCleanup(client.drop_database, self.db.name)
        ensure_indexes(self.db)
        self.kid = self.db.users.insert_one({"role": "kid", "points": 0, "name": "孩子"}).inserted_id
        self.quest = self.db.quests.insert_one(
            {"title": "阅读", "points": 10, "active": True, "times_per_period": 1}).inserted_id

    def test_last_slot_rejection_resubmit_and_concurrent_approval(self):
        gate = Barrier(2)
        now = datetime.now(timezone.utc)
        def submit(key):
            gate.wait(timeout=10)
            return submit_claim(self.db, self.quest, self.kid, now, key)
        with ThreadPoolExecutor(max_workers=2) as pool:
            submitted = [r for r, _ in pool.map(submit, ["a", "b"]) if r]
            self.assertEqual(len(submitted), 1)
            self.assertEqual(self.db.transactions.count_documents({}), 0)
            decide_quest_claim(self.db, submitted[0]["_id"], False, {})
            new, error = submit_claim(self.db, self.quest, self.kid, now, "c")
            self.assertIsNone(error)
            def approve(name):
                gate.wait(timeout=10)
                return decide_quest_claim(self.db, new["_id"], True, {"name": name})
            self.assertEqual(sum(bool(r) for r in pool.map(approve, ["甲", "乙"])), 1)
        self.assertEqual(self.db.transactions.count_documents({}), 1)
        self.assertEqual(self.db.users.find_one({"_id": self.kid})["points"], 10)

    def test_statement_respects_family_midnight_and_prior_period_refund(self):
        from datetime import timedelta
        from zoneinfo import ZoneInfo
        from app.queries.statements import statement
        day = datetime(2026, 12, 12, tzinfo=ZoneInfo("Asia/Shanghai"))
        for minutes, amount, kind in [(-20, 80, "parent_award"), (-1, -30, "redeem"),
                                      (0, 10, "quest"), (1, 30, "refund"), (1440, -5, "parent_deduct")]:
            self.db.transactions.insert_one({"kid_id": self.kid, "kind": kind, "delta": amount,
                                             "created_at": day + timedelta(minutes=minutes)})
        self.db.users.update_one({"_id": self.kid}, {"$set": {"points": 85}})
        for seq, (period, status) in enumerate([("2026-12-11", "approved"), ("2026-12-12", "pending"),
                                                ("2026-W50", "approved"), ("once", "rejected")]):
            self.db.quest_claims.insert_one({"kid_id": self.kid, "quest_id": self.quest, "seq": seq,
                                             "period": period, "created_at": day, "status": status})
        data = statement(self.db, self.kid, day, day)
        self.assertEqual([data["balances"][k] for k in ("opening", "net", "closing", "discrepancies")],
                         [50, 40, 90, 0])
        self.assertEqual(data["totals"]["net_cost"], -30)
        self.assertEqual(data["totals"]["earned"], 10)
        self.assertEqual(data["pass_rate"], 50)
        self.assertEqual(data["claims"]["pending"], 1)
