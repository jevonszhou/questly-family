"""Business continuity on an isolated BSON copy, including cases absent in a live backup."""
import os
import unittest

from bson import BSON, ObjectId
from pymongo import MongoClient

from app.db import ensure_indexes
from app.models import claim_quest, create_kid, now
from app.services.family_check import check_family
from app.services.quests import decide_quest_claim
from app.services.redemptions import decide_redemption, redeem


URI = os.environ.get("QUESTLY_TEST_MONGO_URI")


@unittest.skipUnless(URI, "Use a disposable MongoDB replica set")
class RestoreContinuity(unittest.TestCase):
    def test_pending_work_can_be_resumed_once_on_a_detached_copy(self):
        client = MongoClient(URI, tz_aware=True)
        self.addCleanup(client.close)
        source, restored = [client[f"questly_test_restore_{ObjectId()}"] for _ in range(2)]
        for db in (source, restored):
            self.addCleanup(client.drop_database, db.name)
        ensure_indexes(source)

        actor = {"_id": ObjectId(), "role": "parent", "name": "Parent"}
        source.users.insert_one(actor)
        uid = create_kid(source, "Child", "🦁", "#004cb0", points=25, actor=actor)
        kid = source.users.find_one(uid)
        quest = {"title": "Read", "repeat": "daily", "active": True, "points": 4}
        reward = {"title": "Gift", "cost": 8, "stock": 1, "stock_mode": "fixed", "active": True}
        source.quests.insert_one(quest)
        source.rewards.insert_one(reward)
        claim, error = claim_quest(source, quest, kid, now(), "test-restore-claim")
        self.assertIsNone(error)
        order, error = redeem(source, kid, reward, now(), "test-restore-reward")
        self.assertIsNone(error)
        expected = check_family(source)
        self.assertEqual(expected["pending_redemptions"], 1)
        self.assertEqual(sum(expected.values()), 1)

        # The production drill uses mongorestore. This fixture exercises only business data.
        with client.start_session(snapshot=True) as snapshot:
            for name in source.list_collection_names():
                rows = [BSON.encode(row).decode() for row in source[name].find(session=snapshot)]
                if rows:
                    restored[name].insert_many(rows)
        ensure_indexes(restored)

        self.assertEqual(check_family(restored), expected)
        self.assertEqual(restored.users.find_one(uid)["points"], 17)
        self.assertEqual(restored.rewards.find_one(reward["_id"])["stock"], 0)
        parent = restored.users.find_one(actor["_id"])
        self.assertIsNotNone(decide_quest_claim(restored, claim["_id"], True, parent))
        self.assertIsNone(decide_quest_claim(restored, claim["_id"], True, parent))
        refund = decide_redemption(restored, order["_id"], False, parent)
        self.assertEqual(refund["refund_amount"], 8)
        self.assertIsNone(decide_redemption(restored, order["_id"], False, parent))
        self.assertEqual(restored.users.find_one(uid)["points"], 29)
        self.assertEqual(restored.rewards.find_one(reward["_id"])["stock"], 1)
        self.assertFalse(any(check_family(restored).values()))
        self.assertEqual(source.users.find_one(uid)["points"], 17)
        self.assertEqual(source.quest_claims.find_one(claim["_id"])["status"], "pending")
        self.assertEqual(check_family(source), expected)
