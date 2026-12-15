import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

from bson import ObjectId
from pymongo import MongoClient

from app.db import ensure_indexes
from app.models import claim_quest, create_kid, now, period_key
from app.services.ledger import family_totals, records_for
from app.services.points import PointsRequestConflict, PointsRuleError, adjust_points, manual_rules
from app.services.quests import decide_quest_claim
from app.services.redemptions import decide_redemption, redeem


URI = os.environ.get("QUESTLY_TEST_MONGO_URI")


@unittest.skipUnless(URI, "Set QUESTLY_TEST_MONGO_URI to a disposable MongoDB replica set")
class FamilyPointsTests(unittest.TestCase):
    def setUp(self):
        self.client = MongoClient(URI, tz_aware=True)
        self.addCleanup(self.client.close)
        self.db = self.client[f"questly_points_test_{ObjectId()}"]
        self.addCleanup(self.client.drop_database, self.db.name)
        ensure_indexes(self.db)
        self.kid = {"_id": ObjectId(), "role": "kid", "name": "Child", "points": 80}
        self.actor = {"_id": ObjectId(), "name": "Parent"}
        self.db.users.insert_one(self.kid)

    def test_opening_is_balance_only_and_keeps_legacy_awards(self):
        self.db.family_settings.update_one({"_id": "family"}, {"$set": {"points_rules.max_manual_delta": 2}})
        kid = create_kid(self.db, "Opening", None, None, points=100000, actor=self.actor)
        user = self.db.users.find_one(kid)
        self.assertEqual((user["points"], user["lifetime_points"]), (100000, 0))
        tx, = records_for(self.db, kid, kind="opening_balance")["rows"]
        self.assertEqual((tx["balance_before"], tx["balance_after"]), (0, 100000))
        self.assertFalse(tx["pet_effect"]["applied"])
        self.assertEqual(self.db.pet_events.count_documents({"kid_id": kid}), 0)
        self.assertEqual(self.db.notifications.count_documents({"user_id": kid}), 0)
        self.assertEqual(records_for(self.db, kid, kind="parent_award")["rows"], [])
        adjust_points(self.db, kid, 2, "初始积分", self.actor)
        self.assertEqual(self.db.users.find_one(kid)["lifetime_points"], 2)
        totals = family_totals(self.db, {})
        self.assertEqual((totals["opening"], totals["earned"], totals["other_credits"], totals["net"]),
                         (100000, 2, 0, 100002))
        empty = create_kid(self.db, "Empty", None, None)
        self.assertEqual(self.db.transactions.count_documents({"kid_id": empty}), 0)

    def test_concurrent_manual_deductions_keep_the_minimum_balance(self):
        self.db.family_settings.update_one({"_id": "family"}, {"$set": {
            "points_rules.max_manual_delta": 20, "points_rules.min_balance": 60}})
        simultaneous = Barrier(2, timeout=5)

        def deduct(key):
            simultaneous.wait()
            return adjust_points(self.db, self.kid["_id"], -20, "Deduct", self.actor,
                                 kind="parent_deduct", idempotency_key=key)[1]

        with ThreadPoolExecutor(max_workers=2) as workers:
            outcomes = list(workers.map(deduct, ("a", "b")))
        self.assertEqual(sum(entry is not None for entry in outcomes), 1)
        self.assertEqual(self.db.users.find_one(self.kid["_id"])["points"], 60)
        self.assertEqual(self.db.transactions.count_documents({}), 1)

    def test_opening_failure_rolls_back_child_and_pet(self):
        with patch("app.services.points.apply_points_in_session", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                create_kid(self.db, "Failed", None, None, points=8)
        self.assertIsNone(self.db.users.find_one({"name": "Failed"}))
        self.assertEqual(self.db.pets.count_documents({}), 0)
        self.assertEqual(self.db.transactions.count_documents({}), 0)

    def test_manual_rules_apply_to_new_requests_only_and_guard_the_floor(self):
        def post(delta, key):
            return adjust_points(self.db, self.kid["_id"], delta, "Manual", self.actor,
                                 kind="parent_award" if delta > 0 else "parent_deduct",
                                 idempotency_key=key)

        rules = self.db.family_settings
        rules.update_one({"_id": "family"}, {"$unset": {"points_rules": ""}})
        self.assertEqual(manual_rules(self.db)["max_manual_delta"], 1000)
        post(10, "replay")
        rules.update_one({"_id": "family"}, {"$set": {
            "points_rules.max_manual_delta": 5, "points_rules.min_balance": 85}})
        self.assertTrue(post(10, "replay")[1]["replayed"])
        for delta in (6, -6, 0, True, 1.5, 1001):
            with self.assertRaises(PointsRuleError):
                post(delta, "invalid")
        self.assertEqual(post(-5, "edge")[0]["points"], 85)
        self.assertEqual(post(-1, "floor"), (None, None))
        self.assertEqual(self.db.users.find_one(self.kid["_id"])["lifetime_points"], 10)
        rules.update_one({"_id": "family"}, {"$set": {"points_rules.max_manual_delta": 0}})
        with self.assertRaises(PointsRuleError):
            post(1, "disabled")
        self.assertEqual(self.db.transactions.count_documents({}), 2)
        rules.update_one({"_id": "family"}, {"$set": {"points_rules.max_manual_delta": 3000}})
        self.assertEqual(manual_rules(self.db)["max_manual_delta"], 1000)

    def test_last_quest_slot_is_shared_by_two_clients_and_can_be_released(self):
        quest = {"title": "Read", "points": 10, "repeat": "daily", "active": True}
        self.db.quests.insert_one(quest)
        at = now()
        simultaneous = Barrier(2, timeout=5)

        def send(key):
            simultaneous.wait()
            claim, error = claim_quest(self.db, quest, self.kid, at, key)
            return key, claim, error

        with ThreadPoolExecutor(max_workers=2) as workers:
            outcomes = list(workers.map(send, ("request-a", "request-b")))
        accepted = [(key, claim) for key, claim, error in outcomes if error is None]
        self.assertEqual(len(accepted), 1)
        self.assertEqual(self.db.quest_claims.count_documents({}), 1)
        request, claim = accepted[0]
        self.assertTrue(claim_quest(self.db, quest, self.kid, at, request)[0]["replayed"])
        decide_quest_claim(self.db, claim["_id"], False, self.actor)
        another, error = claim_quest(self.db, quest, self.kid, at, "request-c")
        self.assertIsNone(error)
        self.assertGreater(another["seq"], claim["seq"])

    def test_submission_requires_current_step_ids_and_resets_progress(self):
        quest = {"title": "Read", "points": 10, "repeat": "daily", "active": True,
                 "times_per_period": 2, "subtasks": [{"id": "current", "text": "Read"}]}
        self.db.quests.insert_one(quest)
        at = now()
        steps = {"quest_id": quest["_id"], "kid_id": self.kid["_id"],
                 "period": period_key("daily", at)}
        self.db.quest_progress.insert_one({**steps, "done": ["removed-step"]})
        claim, error = claim_quest(self.db, quest, self.kid, at, "request")
        self.assertIsNone(claim)
        self.assertIn("1", error)
        self.db.quest_progress.update_one(steps, {"$addToSet": {"done": "current"}})
        self.assertIsNotNone(claim_quest(self.db, quest, self.kid, at, "request")[0])
        self.assertIsNone(self.db.quest_progress.find_one(steps))
        self.assertIsNone(claim_quest(self.db, quest, self.kid, at, "next")[0])

    def test_point_request_retries_match_original_child_actor_and_content(self):
        args = (self.db, self.kid["_id"], 10, "Reading", self.actor)
        first = adjust_points(*args, idempotency_key="original")[1]
        retry = adjust_points(*args, idempotency_key="original")[1]
        self.assertEqual(first["_id"], retry["_id"])
        self.assertTrue(retry["replayed"])
        for update in (
            (ObjectId(), 10, "Reading", self.actor),
            (self.kid["_id"], 11, "Reading", self.actor),
            (self.kid["_id"], 10, "Different", self.actor),
            (self.kid["_id"], 10, "Reading", {"_id": ObjectId(), "name": self.actor["name"]}),
        ):
            with self.assertRaises(PointsRequestConflict):
                adjust_points(self.db, *update, idempotency_key="original")
        self.assertEqual(self.db.transactions.count_documents({}), 1)
        self.assertEqual(self.db.users.find_one(self.kid["_id"])["points"], 90)

    def test_inactive_child_cannot_start_a_write_but_can_receive_a_refund(self):
        reward = {"title": "Gift", "active": True, "stock": 2, "cost": 30}
        self.db.rewards.insert_one(reward)
        order, error = redeem(self.db, self.kid, reward, idempotency_key="buy")
        self.assertIsNone(error)
        self.db.users.update_one({"_id": self.kid["_id"]}, {"$set": {"status": "inactive"}})
        self.assertEqual(adjust_points(self.db, self.kid["_id"], 5, "Manual", self.actor),
                         (None, None))
        self.assertIsNone(redeem(self.db, self.kid, reward, idempotency_key="second")[0])
        self.assertEqual(self.db.rewards.find_one(reward["_id"])["stock"], 1)
        decide_redemption(self.db, order["_id"], False, self.actor)
        decide_redemption(self.db, order["_id"], False, self.actor)
        self.assertEqual(self.db.users.find_one(self.kid["_id"])["points"], 80)
        self.assertEqual(self.db.rewards.find_one(reward["_id"])["stock"], 2)
        self.assertEqual(self.db.transactions.count_documents({"kind": "refund"}), 1)

