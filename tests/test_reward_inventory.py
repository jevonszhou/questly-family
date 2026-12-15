import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

from bson import ObjectId
from pymongo import MongoClient

from app.db import ensure_indexes
from app.models import now, stock_bucket, stock_left
from app.services.redemptions import decide_redemption, redeem


URI = os.environ.get("QUESTLY_TEST_MONGO_URI")


@unittest.skipUnless(URI, "Set QUESTLY_TEST_MONGO_URI to a disposable MongoDB replica set")
class RewardInventoryTests(unittest.TestCase):
    def setUp(self):
        self.client = MongoClient(URI, tz_aware=True)
        self.addCleanup(self.client.close)
        self.db = self.client[f"questly_stock_test_{ObjectId()}"]
        self.addCleanup(self.client.drop_database, self.db.name)
        ensure_indexes(self.db)
        self.parent = {"_id": ObjectId(), "name": "Parent"}
        self.children = [{"_id": ObjectId(), "name": name, "role": "kid", "points": 80}
                         for name in ("A", "B")]
        self.db.users.insert_many(self.children)
        self.kid = self.children[0]
        self.stamp = now()

    def reward(self, mode, **fields):
        record = {"title": "Gift", "active": True, "cost": 30, "stock_mode": mode,
                  "stock_generation": 1, **fields}
        self.db.rewards.insert_one(record)
        return record

    def test_price_change_rejects_stale_quote_and_delivered_order_does_not_debit_twice(self):
        reward = self.reward("fixed", stock=2)
        self.db.rewards.update_one({"_id": reward["_id"]}, {"$set": {"cost": 35}})
        old, error = redeem(self.db, self.kid, reward, self.stamp, "before")
        self.assertIsNone(old)
        self.assertIn("价格", error)
        self.assertEqual(self.db.rewards.find_one(reward["_id"])["stock"], 2)
        self.assertEqual(self.db.transactions.count_documents({}), 0)
        order, error = redeem(self.db, self.kid, reward, self.stamp, "buy", quoted_cost=35)
        self.assertIsNone(error)
        self.assertEqual(order["cost"], 35)
        decide_redemption(self.db, order["_id"], True, self.parent)
        self.assertIsNone(decide_redemption(self.db, order["_id"], False, self.parent))
        self.assertTrue(redeem(self.db, self.kid, reward, self.stamp, "buy")[0]["replayed"])
        self.assertEqual(self.db.users.find_one(self.kid["_id"])["points"], 45)
        self.assertEqual(self.db.transactions.count_documents({}), 1)

    def test_periodic_refund_uses_the_original_bucket_after_mode_change_and_uses_original_debit(self):
        reward = self.reward("periodic", stock_limit=1, stock_period="daily", stock_scope="family")
        order, error = redeem(self.db, self.kid, reward, self.stamp, "buy")
        self.assertIsNone(error)
        self.assertEqual(stock_left(self.db, reward, self.children[1], self.stamp), 0)
        self.assertEqual(stock_left(self.db, reward, self.kid, self.stamp + timedelta(days=1)), 1)
        self.db.rewards.update_one({"_id": reward["_id"]},
                                   {"$set": {"stock_mode": "fixed", "stock": 7,
                                             "stock_generation": 2, "cost": 50}})
        self.db.redemptions.update_one({"_id": order["_id"]}, {"$set": {"cost": 31}})
        result = decide_redemption(self.db, order["_id"], False, self.parent)
        self.assertEqual(result["refund_amount"], 30)
        self.assertEqual(result["stock_release"], "released")
        self.assertIsNone(decide_redemption(self.db, order["_id"], False, self.parent))
        entry = self.db.transactions.find_one({"_id": result["refund_transaction_id"]})
        self.assertEqual(entry["reversal_of"], order["debit_transaction_id"])
        self.assertEqual(self.db.stock_usage.find_one(order["stock_reservation"])["used"], 0)
        self.assertEqual(self.db.rewards.find_one(reward["_id"])["stock"], 7)
        self.assertEqual(self.db.users.find_one(self.kid["_id"])["points"], 80)

    def test_fixed_refund_does_not_restore_a_reset_inventory(self):
        reward = self.reward("fixed", stock=2)
        order, error = redeem(self.db, self.kid, reward, self.stamp)
        self.assertIsNone(error)
        self.db.rewards.update_one({"_id": reward["_id"]}, {"$set": {"stock": 5, "stock_generation": 2}})
        result = decide_redemption(self.db, order["_id"], False, self.parent)
        self.assertEqual(result["stock_release"], "configuration_changed")
        self.assertEqual(self.db.rewards.find_one(reward["_id"])["stock"], 5)
        self.assertEqual(self.db.users.find_one(self.kid["_id"])["points"], 80)

    def test_legacy_order_without_reservation_refunds_without_guessing_the_stock(self):
        reward = self.reward("unlimited")
        order, error = redeem(self.db, self.kid, reward, self.stamp)
        self.assertIsNone(error)
        self.db.redemptions.update_one({"_id": order["_id"]}, {"$unset": {"stock_snapshot": ""}})
        self.db.rewards.update_one({"_id": reward["_id"]},
                                   {"$set": {"stock_mode": "fixed", "stock": 4, "stock_generation": 2}})
        result = decide_redemption(self.db, order["_id"], False, self.parent)
        self.assertEqual(result["stock_release"], "legacy_unknown")
        self.assertEqual(self.db.rewards.find_one(reward["_id"])["stock"], 4)
        self.assertEqual(self.db.users.find_one(self.kid["_id"])["points"], 80)

    def test_two_children_cannot_take_the_last_shared_slot(self):
        reward = self.reward("periodic", stock_limit=1, stock_period="daily", stock_scope="family")
        barrier = Barrier(2, timeout=5)

        def attempt(kid):
            barrier.wait()
            return redeem(self.db, kid, reward, self.stamp)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, self.children))
        self.assertEqual(sum(order is not None for order, _ in results), 1)
        self.assertEqual(self.db.transactions.count_documents({"kind": "redeem"}), 1)
        self.assertEqual(self.db.stock_usage.find_one(stock_bucket(reward, self.kid, self.stamp))["used"], 1)
