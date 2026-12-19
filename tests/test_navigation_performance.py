"""Read-path budgets and state isolation for family navigation."""
import os
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from bson import ObjectId
from pymongo import MongoClient, monitoring

from app import create_app
from app.db import ensure_indexes
from app.models import pending_claims, pending_redemptions, period_key, quests_for_kid


class PublicAssets(unittest.TestCase):
    def test_only_versioned_public_assets_are_immutable(self):
        app = create_app({"TESTING": True, "SECRET_KEY": "test-only", "PUBLIC_ORIGIN": "",
                          "SESSION_COOKIE_SECURE": False})
        self.addCleanup(app.extensions["mongo_client"].close)
        client = app.test_client()
        banner = "/static/icons/preview/meadow.avif"
        for path in [banner, "/static/icons/preview/meadow-still.webp", "/static/manifest.webmanifest", "/static/icons/icon-192.png",
                     "/static/js/family-preview.js", "/static/css/family-layout.css"]:
            with self.subTest(path=path), client.get(path + "?v=1") as response:
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.cache_control.public)
                self.assertTrue(response.cache_control.immutable)
                self.assertEqual(response.cache_control.max_age, 31536000)
                self.assertNotIn("Set-Cookie", response.headers)
                if path.endswith(".webp"):
                    self.assertEqual(response.mimetype, "image/webp")
                if path == banner:
                    self.assertEqual(response.mimetype, "image/avif")
                    self.assertEqual(response.data[4:12], b"ftypavis")
                    self.assertLess(len(response.data), 512 * 1024)
        for path in [banner, banner + "?v=bad", "/service-worker.js?v=1",
                     "/static/missing.webp?v=1", "/login?v=1"]:
            with self.subTest(path=path), client.get(path) as response:
                self.assertFalse(response.cache_control.immutable)
        with client.get(banner + "?v=1", headers={"Range": "bytes=0-15"}) as part:
            self.assertEqual(part.status_code, 206)
            self.assertEqual(len(part.data), 16)

    def test_public_assets_do_not_load_private_sessions(self):
        app = create_app({"TESTING": True, "SECRET_KEY": "test-only", "PUBLIC_ORIGIN": "",
                          "SESSION_COOKIE_SECURE": False})
        self.addCleanup(app.extensions["mongo_client"].close)
        client = app.test_client()
        with client.session_transaction() as sess:
            sess.update(account_session="fake-test-session", huawei_setup="fake-setup")
        with patch("app.families.registry", side_effect=AssertionError("private lookup")):
            for url in ["/static/js/partial-navigation.js?v=16", "/service-worker.js", "/favicon.ico"]:
                with client.get(url) as response:
                    self.assertEqual(response.status_code, 200)
                    self.assertNotIn("Set-Cookie", response.headers)


class Finds(monitoring.CommandListener):
    def __init__(self):
        self.names = []

    def started(self, event):
        if event.command_name == "find":
            self.names.append(event.command["find"])

    def succeeded(self, event):
        pass

    def failed(self, event):
        pass


URI = os.environ.get("QUESTLY_TEST_MONGO_URI")


@unittest.skipUnless(URI, "Use a disposable MongoDB replica set")
class ReadBudget(unittest.TestCase):
    def setUp(self):
        self.queries = Finds()
        client = MongoClient(URI, event_listeners=[self.queries])
        self.addCleanup(client.close)
        self.db = client["questly_test_budget_" + str(ObjectId())]
        self.addCleanup(client.drop_database, self.db.name)
        ensure_indexes(self.db)

    def test_periodic_stock_batched_with_counter_fallback(self):
        from app.models import annotate_rewards, stock_bucket, stock_left
        child = {"_id": ObjectId()}
        now = datetime(2026, 12, 18, tzinfo=timezone.utc)
        rewards = [{"_id": ObjectId(), "cost": 1, "stock_mode": "periodic",
                    "stock_limit": 4, "stock_period": "daily",
                    "stock_scope": "family" if n % 2 else "child", "stock_generation": n}
                   for n in range(24)]
        for n, reward in enumerate(rewards):
            bucket = stock_bucket(reward, child, now)
            if n % 3 == 0:
                self.db.stock_usage.insert_one({**bucket, "used": n % 5})
            for status in ["approved", "pending", "rejected"]:
                self.db.redemptions.insert_one({"reward_id": reward["_id"],
                                                "status": status, "stock_reservation": bucket})
        expected = [stock_left(self.db, item, child, now) for item in rewards]
        self.queries.names.clear()
        actual = annotate_rewards(self.db, rewards, child, now)
        self.assertEqual([item["left"] for item in actual], expected)
        self.assertEqual(self.queries.names.count("stock_usage"), 1)

    def test_batched_claims_steps_period_and_child_boundaries(self):
        kid, other = {"_id": ObjectId(), "quest_claim_revision": 5}, ObjectId()
        stamp = datetime(2026, 12, 14, 15, 59, tzinfo=timezone.utc)
        for i in range(40):
            repeat = ("daily", "weekly", "monthly", "once")[i % 4]
            key = period_key(repeat, stamp)
            qid = self.db.quests.insert_one({
                "active": True, "repeat": repeat, "title": str(i), "times_per_period": 2,
                "assigned_to": [kid["_id"]] if i % 2 else [], "subtasks": [{"id": "one"}, {"id": "two"}],
            }).inserted_id
            own = {"quest_id": qid, "kid_id": kid["_id"], "period": key}
            self.db.quest_claims.insert_many([
                {**own, "seq": 1, "status": "approved"}, {**own, "seq": 2, "status": "pending"},
                {**own, "seq": 3, "status": "rejected"}, {**own, "seq": 1, "period": "past", "status": "approved"},
                {**own, "seq": 1, "kid_id": other, "status": "approved"},
            ])
            self.db.quest_progress.insert_many([
                {**own, "done": ["two", "removed"], "revision": i+1},
                {**own, "period": "past", "done": ["one"]},
                {**own, "kid_id": other, "done": ["one"]},
            ])
        self.db.quests.insert_many([{"active": True, "assigned_to": [other]}, {"active": False}])
        self.queries.names.clear()
        rows = quests_for_kid(self.db, kid, stamp)
        self.assertEqual(self.queries.names, ["quests", "quest_claims", "quest_progress"])
        self.assertEqual(len(rows), 40)
        for row in rows:
            self.assertEqual((row["done_count"], row["pending_count"], row["state"]), (1, 1, "pending"))
            self.assertEqual(row["ticked"], {"two"})
            self.assertEqual(row["progress_version"], f"{row['period']}:5:{int(row['title'])+1}")

    def test_no_steps_or_tasks_skip_unneeded_queries(self):
        self.queries.names.clear()
        kid = {"_id": ObjectId()}
        stamp = datetime.now(timezone.utc)
        self.assertEqual(quests_for_kid(self.db, kid, stamp), [])
        self.assertEqual(self.queries.names, ["quests"])
        self.db.quests.insert_one({"title": "Read", "active": True})
        self.queries.names.clear()
        self.assertEqual(quests_for_kid(self.db, kid, stamp)[0]["state"], "open")
        self.assertEqual(self.queries.names, ["quests", "quest_claims"])

    def test_selected_child_filter_does_not_change_unfiltered_approvals(self):
        first, second = ObjectId(), ObjectId()
        for kid in (first, second):
            item = {"kid_id": kid, "status": "pending", "created_at": datetime.now(timezone.utc)}
            self.db.quest_claims.insert_one(dict(item))
            self.db.redemptions.insert_one({**item, "cost": 3})
        for select in (pending_claims, pending_redemptions):
            self.assertEqual(len(select(self.db)), 2)
            self.assertEqual([r["kid_id"] for r in select(self.db, kid_id=first)], [first])
