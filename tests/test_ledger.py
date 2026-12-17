import os
import unittest
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from bson import ObjectId
from pymongo import MongoClient

from app.services.ledger import family_totals, records_for
from app.views.preview import _trend


URI = os.environ.get("QUESTLY_TEST_MONGO_URI")


@unittest.skipUnless(URI, "Set QUESTLY_TEST_MONGO_URI to a disposable MongoDB replica set")
class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.client = MongoClient(URI, tz_aware=True)
        self.addCleanup(self.client.close)
        self.db = self.client[f"questly_ledger_test_{ObjectId()}"]
        self.addCleanup(self.client.drop_database, self.db.name)
        self.child = ObjectId()
        self.start = datetime(2026, 12, 1, tzinfo=ZoneInfo("Asia/Shanghai"))

    def entry(self, kind, delta, when, *, child=None, reason="Example"):
        return self.db.transactions.insert_one(
            {"kind": kind, "delta": delta, "kid_id": child or self.child,
             "reason": reason, "created_at": when}
        ).inserted_id

    def test_wallet_period_matches_ledger_across_local_midnight(self):
        local = self.start + timedelta(days=29, hours=15)
        self.entry("quest", 200, self.start - timedelta(milliseconds=1))
        self.entry("opening_balance", 40, self.start)
        self.entry("parent_award", 3, self.start + timedelta(days=23, milliseconds=-1))
        self.entry("redeem", -10, self.start + timedelta(days=23))
        self.entry("refund", 10, local)
        self.entry("parent_deduct", -12, local)
        self.entry("quest", 2, local)
        self.entry("quest", 888, local, child=ObjectId())
        self.entry("quest", 9, self.start + timedelta(days=30))
        for period, net, earned in ((7, -10, 2), (30, 33, 5)):
            chart = _trend(self.db, self.child, local, period)
            self.assertEqual((chart["net"], chart["credit"], chart["debit"]), (net, earned, 22))
            empty = _trend(self.db, ObjectId(), local, period)
            self.assertEqual((empty["net"], empty["credit"], empty["debit"]), (0, 0, 0))
            self.assertEqual(len(empty["points"]), period)

    def test_ledger_cursor_is_child_scoped_and_search_is_literal(self):
        ids = [self.entry("quest", 5, self.start, reason="Read .*") for _ in range(5)]
        foreign = self.entry("quest", 6, self.start, child=ObjectId(), reason="Read .*")
        self.entry("refund", 5, self.start, reason="Read .*")
        self.entry("quest", 6, self.start, reason="Read book")
        first = records_for(self.db, self.child, kind="quest", search=".*", limit=2)
        self.assertEqual([row["_id"] for row in first["rows"]], ids[-2:][::-1])
        second = records_for(self.db, self.child, kind="quest", search=".*",
                             before=first["next_cursor"], limit=2)
        self.assertEqual([row["_id"] for row in second["rows"]], ids[1:3][::-1])
        last = records_for(self.db, self.child, kind="quest", search=".*",
                           before=second["next_cursor"], limit=2)
        self.assertEqual([row["_id"] for row in last["rows"]], ids[:1])
        self.assertIsNone(last["next_cursor"])
        self.assertEqual(records_for(self.db, self.child, kind="quest", search=".*",
                                     before=str(foreign), limit=2), first)

    def test_refunds_and_other_credits_reconcile_without_being_counted_as_earned(self):
        end = self.start + timedelta(days=30)
        for kind, delta in (
            ("quest", 10), ("parent_award", 4), ("parent_deduct", -2),
            ("redeem", -6), ("refund", 6), ("legacy", 3), ("legacy", -1),
        ):
            self.entry(kind, delta, self.start)
        self.entry("quest", 100, self.start - timedelta(seconds=1))
        self.entry("refund", 100, end)
        summary = family_totals(self.db, {"created_at": {"$gte": self.start, "$lt": end}})
        self.assertEqual((summary["earned"], summary["spent"], summary["refunded"],
                          summary["other_credits"], summary["net"]), (14, 9, 6, 3, 14))
        self.assertIn(("其他变动", 3, 1), summary["breakdown"])
