"""Device contract tests run against the disposable MongoDB replica set."""
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import quote

from bson import ObjectId
from werkzeug.security import generate_password_hash

import test_multifamily as legacy
from app.db import family_db, registry
from app.families import create_family
from app.models import create_kid, now


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.app = legacy.app_for_test()
        self.addCleanup(self.app.extensions["mongo_client"].close)
        self.web = self.app.test_client()

    def test_json_errors_without_cookie_fallback(self):
        for path in ("session", "ledger", "pet-events"):
            result = self.web.get("/api/v1/" + path, base_url=legacy.HOST)
            self.assertEqual(result.status_code, 401)
            self.assertEqual(result.json["status"], 401)
            self.assertIn("no-store", result.headers["Cache-Control"])
        result = self.web.post("/api/v1/devices/login", base_url="http://questly.test", json={})
        self.assertEqual(result.status_code, 403)
        result = self.web.post("/api/v1/devices/login", base_url=legacy.HOST, json=[])
        self.assertEqual(result.status_code, 422)
        result = self.web.post("/api/v1/devices/unlock", base_url=legacy.HOST, json={})
        self.assertEqual(result.status_code, 401)
        self.assertEqual(self.web.post("/parent/award", base_url=legacy.HOST).status_code, 400)


@unittest.skipUnless(legacy.URI, "requires isolated replica set")
class DeviceTests(unittest.TestCase):
    def setUp(self):
        self.app = legacy.app_for_test()
        self.addCleanup(legacy.MultiFamilyTests.tearDown, self)
        with self.app.app_context():
            self.root = registry()
            self.account = self.root.accounts.insert_one({
                "username": "mobile-test", "password_hash": generate_password_hash(legacy.PASSWORD)
            }).inserted_id
            self.family = create_family(self.account, "演练家庭", "Asia/Shanghai", "家长", "8391")
            self.db = family_db(self.family)
            self.parent = self.db.users.find_one({"role": "parent"})["_id"]
            self.kid = create_kid(self.db, "孩子", "🐯", "#008866", pin="2941")

    def call(self, method, path, token=None, data=None, key=None, status=200):
        headers = {}
        if token:
            headers["Authorization"] = "Bearer " + token
        if key:
            headers["Idempotency-Key"] = key
        result = self.app.test_client().open("/api/v1/" + path, base_url=legacy.HOST,
                                             method=method, headers=headers, json=data)
        if status:
            self.assertEqual(result.status_code, status, path + " " + str(result.status_code))
        self.assertIn("no-store", result.headers["Cache-Control"])
        return result

    def login(self):
        return self.call("POST", "devices/login", data={
            "identity": "mobile-test", "password": legacy.PASSWORD}).json

    def unlock(self, member, pair=None):
        return self.call("POST", "devices/unlock", (pair or self.login())["access_token"],
                         {"member_id": str(member), "pin": "8391" if member == self.parent else "2941"}).json

    def test_lock_rotation_and_revocation(self):
        pair = self.login()
        access = pair["access_token"]
        state = self.call("GET", "session", access).json
        self.assertTrue(state["locked"])
        self.assertEqual(len(state["members"]), 2)
        self.assertNotIn("points", str(state))
        self.assertNotIn("pin", str(state))
        self.call("GET", "ledger", access, status=401)
        self.call("POST", "devices/unlock", access, {"member_id": str(self.kid), "pin": "0000"}, status=401)
        unlocked = self.unlock(self.kid, pair)
        self.call("GET", "session", access, status=401)
        self.call("POST", "devices/refresh", pair["refresh_token"], status=401)
        self.call("GET", "session", unlocked["refresh_token"], status=401)
        self.call("POST", "devices/refresh", unlocked["access_token"], status=401)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.call("POST", "devices/refresh",
                                                        unlocked["refresh_token"], status=None), range(2)))
        self.assertEqual(sorted(r.status_code for r in results), [200, 401])
        fresh = next(r.json for r in results if r.status_code == 200)
        self.assertFalse(fresh["locked"])
        locked = self.call("POST", "devices/lock", fresh["access_token"]).json
        self.assertTrue(locked["locked"])
        self.call("DELETE", "devices/current", locked["access_token"], status=204)
        self.call("POST", "devices/refresh", locked["refresh_token"], status=401)
        self.assertEqual(self.root.account_sessions.count_documents({"kind": "device"}), 0)

    def test_device_expiry_and_account_changes(self):
        token = self.unlock(self.kid)
        self.db.users.update_one({"_id": self.kid}, {"$inc": {"auth_version": 1}})
        self.call("GET", "ledger", token["access_token"], status=401)
        self.assertTrue(self.call("GET", "session", token["access_token"]).json["locked"])
        self.root.account_sessions.update_many({}, {"$set": {"access_until": now() - timedelta(seconds=1)}})
        self.call("GET", "session", token["access_token"], status=401)
        refreshed = self.call("POST", "devices/refresh", token["refresh_token"]).json
        self.root.accounts.update_one({"_id": self.account}, {"$set": {"status": "disabled"}})
        self.call("GET", "session", refreshed["access_token"], status=401)
        self.call("POST", "devices/refresh", refreshed["refresh_token"], status=401)

    def test_dashboard_scope_pagination_and_analysis(self):
        parent = self.unlock(self.parent)["access_token"]
        kid = self.unlock(self.kid)["access_token"]
        other = self.db.users.insert_one({"role": "kid", "name": "另一位孩子", "points": 40}).inserted_id
        self.db.quest_claims.insert_many([dict(kid_id=self.kid, status="pending", points=5, quest_id=ObjectId(),
                                               seq=0, period="once", created_at=now()) for _ in range(31)])
        home = self.call("GET", "dashboard", kid).json
        self.assertEqual(home["pending"], {"claims": 31, "redemptions": 0})
        self.assertEqual(len(home["kids"]), 1)
        self.assertIsNone(home["trend"])
        self.assertEqual(home["pet"]["hp"], 100)
        for path in ("dashboard", "ledger", "pet-events"):
            self.call("GET", path + "?kid_id=" + str(other), kid, status=403)
        self.call("GET", "dashboard?kid_id=" + str(ObjectId()), parent, status=404)
        self.call("GET", "parent/pending", kid, status=403)
        first = self.call("GET", "parent/pending?kind=claims", parent).json
        second = self.call("GET", "parent/pending?cursor=" + quote(first["next_cursor"]), parent).json
        self.assertEqual(len(first["items"]), 30)
        self.assertEqual(len(second["items"]), 1)
        self.assertNotIn(second["items"][0]["_id"], {row["_id"] for row in first["items"]})
        with patch("app.billing.analysis_allowed", return_value=False):
            self.call("GET", "parent/analysis", parent, status=403)
            self.assertIsNone(self.call("GET", "dashboard", parent).json["trend"])
        with patch("app.billing.analysis_allowed", return_value=True):
            self.call("GET", "parent/analysis", kid, status=403)
            result = self.call("GET", "parent/analysis?days=7&kid_id=" + str(self.kid), parent).json
            self.assertEqual(result["claims"]["pending"], 31)
            self.assertEqual(len(result["totals"]["days"]), 7)
            self.call("GET", "parent/analysis?days=9999", parent, status=422)
