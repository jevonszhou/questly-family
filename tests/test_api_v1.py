"""Device contract tests run against the disposable MongoDB replica set."""
import re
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

    def test_contract_covers_every_route_and_mutation(self):
        with self.web.get("/static/openapi-v1.json", base_url=legacy.HOST) as response:
            contract = response.json
        expected = {(method.lower(), re.sub(r"<(\w+)>", r"{\1}", rule.rule.removeprefix("/api/v1")))
                    for rule in self.app.url_map.iter_rules() if rule.endpoint.startswith("api_v1.")
                    for method in rule.methods - {"HEAD", "OPTIONS"}}
        paths = contract["paths"]
        self.assertEqual(expected, {(method, path) for path in paths for method in paths[path]})
        ids = set()
        for method, path in expected:
            spec = paths[path][method]
            self.assertNotIn(spec["operationId"], ids)
            ids.add(spec["operationId"])
            if method in ("post", "put") and not path.startswith("/devices/"):
                self.assertIn({"$ref": "#/components/parameters/Key"}, spec["parameters"])
            if path != "/devices/login":
                self.assertTrue(spec["security"])
            self.assertIn("default", spec["responses"])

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

    def test_two_devices_from_task_to_refund(self):
        parent = self.unlock(self.parent)["access_token"]
        child = self.unlock(self.kid)["access_token"]
        task = self.db.quests.insert_one(dict(title="阅读", points=10, active=True, repeat="once",
            subtasks=[{"id": "read", "text": "读一章"}])).inserted_id
        reward = self.db.rewards.insert_one(dict(title="野餐", active=True, cost=30,
                                                stock_mode="fixed", stock=1)).inserted_id
        adjust = f"parent/kids/{self.kid}/adjustments"
        self.call("POST", adjust, child, {"delta": 99, "reason": "越权"}, "bad", 403)
        for delta in (True, 0, 1.5, -1, 1001):
            self.call("POST", adjust, parent, {"delta": delta, "reason": "无效"}, "invalid", 422)
        bonus = {"delta": 85, "reason": "家务"}
        self.call("POST", adjust, parent, bonus, status=422)
        self.call("POST", adjust, parent, bonus, "start")
        self.call("POST", adjust, parent, {"delta": -5, "reason": "未整理"}, "deduct")
        self.call("POST", adjust, parent, dict(bonus, delta=100), "start", 409)
        task_url = f"me/quests/{task}"
        step = task_url + "/steps/read"
        body = dict(period="once", completed=True, version=0)
        self.call("POST", task_url + "/claims", child, {"period": "once"}, "early", 422)
        self.call("PUT", step, child, dict(body, period="yesterday"), "expired", 409)
        self.assertEqual(self.call("PUT", step, child, body, "step").json["version"], 1)
        self.assertTrue(self.call("PUT", step, child, body, "step").json["replayed"])
        self.call("PUT", step, child, dict(body, completed=False), "stale", 409)
        note = dict(period="once", submit_note="读完一章")
        request = self.call("POST", task_url + "/claims", child, note, "submit").json
        self.assertEqual((request["status"], request["points"], request["pet"]["hp"]), ("pending", 80, 95))
        self.call("PUT", step, child, dict(body, version=1), "previous-step", 409)
        self.call("POST", task_url + "/claims", child, note, "another", 422)
        pending = self.call("GET", "parent/pending", parent).json["items"][0]
        self.assertEqual(pending["submit_note"], note["submit_note"])
        decision = f"parent/claims/{request['id']}/decision"
        approve = dict(decision="approve", review_note="做得好")
        self.call("POST", decision, parent, dict(approve, points=800), "bad-value", 422)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.call("POST", decision, parent, approve, "approve").json, range(2)))
        self.assertEqual(sorted(r["replayed"] for r in results), [False, True])
        self.assertEqual(len({r["transaction_id"] for r in results}), 1)
        self.call("POST", decision, parent, approve, "new-decision", 409)
        replay = self.call("POST", task_url + "/claims", child, note, "submit").json
        self.assertEqual((replay["status"], replay["points"], replay["pet"]["hp"]), ("approved", 90, 100))
        buy = f"me/rewards/{reward}/redemptions"
        self.call("POST", buy, child, {"expected_cost": 29}, "price", 409)
        order = self.call("POST", buy, child, {"expected_cost": 30}, "buy").json
        self.assertEqual(order["points"], 60)
        self.assertEqual(self.db.rewards.find_one({"_id": reward})["stock"], 0)
        self.assertEqual(self.call("GET", "parent/pending?kind=redemptions", parent).json["items"][0]["_id"],
                         order["id"])
        reject = f"parent/redemptions/{order['id']}/decision"
        refunded = self.call("POST", reject, parent, {"decision": "reject"}, "refund").json
        self.assertEqual((refunded["status"], refunded["points"], refunded["pet"]["hp"]), ("rejected", 90, 100))
        self.assertTrue(self.call("POST", reject, parent, {"decision": "reject"}, "refund").json["replayed"])
        self.assertEqual(self.db.rewards.find_one({"_id": reward})["stock"], 1)
        self.assertEqual(self.db.users.find_one({"_id": self.kid})["lifetime_points"], 95)
        self.assertEqual(self.db.notifications.count_documents({"event": "approval_waiting"}), 2)
        ledger = self.call("GET", "ledger", child).json["items"]
        self.assertEqual(sum(r["delta"] for r in ledger), 90)
        self.assertEqual(len(ledger), 5)
        events = self.call("GET", "pet-events?transaction=" + replay["transaction_id"], child).json["items"]
        self.assertEqual(events[0]["applied_hp_delta"], 5)
        self.assertEqual(self.call("GET", "dashboard", child).json["points"], 90)

    def test_inventory_rollback_and_permission_checks(self):
        kid = self.unlock(self.kid)["access_token"]
        reward = self.db.rewards.insert_one(dict(title="活动", active=True, cost=30, stock=1)).inserted_id
        path = f"me/rewards/{reward}/redemptions"
        self.call("POST", path, kid, {"expected_cost": 30}, "no-points", 422)
        self.assertEqual(self.db.rewards.find_one({"_id": reward})["stock"], 1)
        self.assertEqual(self.db.api_commands.count_documents({}), 0)
        self.assertEqual(self.db.redemptions.count_documents({}), 0)
        self.call("POST", "me/quests/" + str(ObjectId()) + "/claims", kid, {"period": "once"}, "missing", 404)
        self.db.users.update_one({"_id": self.kid}, {"$set": {"status": "inactive"}})
        self.call("POST", path, kid, {"expected_cost": 30}, "disabled", 401)

    @patch("app.billing.analysis_allowed", return_value=True)
    def test_export_permission_masking_replay_and_audit(self, allowed):
        parent = self.unlock(self.parent)["access_token"]
        kid = self.unlock(self.kid)["access_token"]
        url = f"parent/kids/{self.kid}/adjustments"
        self.call("POST", url, parent, {"delta": 5, "reason": "测试"}, "credit")
        params = dict(format="json", cols=["reason", "delta", "_id"])
        self.call("POST", "parent/exports", kid, params, "export", 403)
        self.call("POST", "parent/exports", parent, dict(params, cols=["pin_hash"]), "bad", 400)
        first = self.call("POST", "parent/exports", parent, params, "export")
        self.assertEqual(first.json[0]["原因"], "已隐藏")
        self.assertEqual(first.json[0]["积分变动"], 5)
        replay = self.call("POST", "parent/exports", parent, params, "export")
        self.assertEqual(first.json, replay.json)
        self.assertEqual(first.headers["X-Export-Id"], replay.headers["X-Export-Id"])
        self.assertEqual(replay.headers["Idempotency-Replayed"], "true")
        self.call("POST", "parent/exports", parent, dict(params, privacy="full"), "export", 409)
        self.call("POST", url, parent, {"delta": 2, "reason": "第二笔"}, "second")
        self.call("POST", "parent/exports", parent, params, "export", 409)
        self.assertEqual(self.db.audit_logs.count_documents({"action": "history.export"}), 1)
        allowed.return_value = False
        self.call("POST", "parent/exports", parent, params, "export", 403)

    def test_cookie_and_device_share_ledger_but_not_write_identity(self):
        self.get = legacy.MultiFamilyTests.get.__get__(self)
        self.post = legacy.MultiFamilyTests.post.__get__(self)
        web = self.app.test_client()
        self.post(web, "/login", "/login", identity="mobile-test", password=legacy.PASSWORD)
        legacy.MultiFamilyTests.unlock(self, web, self.parent, "8391")
        token = self.unlock(self.kid)["access_token"]
        path = "/api/v1/ledger"
        self.assertEqual(self.get(web, path).status_code, 200)
        self.assertEqual(web.get(path, base_url=legacy.HOST,
                                 headers={"Authorization": "Bearer invalid"}).status_code, 401)
        self.assertEqual(web.post(f"/api/v1/parent/kids/{self.kid}/adjustments", base_url=legacy.HOST,
                                  json={"delta": 80, "reason": "未提供设备令牌"}).status_code, 401)
        self.post(web, "/parent/award", "/parent/", kid_id=str(self.kid), amount="80",
                  reason="家务", idempotency_key="form-credit")
        self.post(web, "/parent/award", "/parent/", kid_id=str(self.kid), amount="5",
                  reason="整理", negate="1", idempotency_key="form-debit")
        home = self.call("GET", "dashboard", token).json
        self.assertEqual((home["points"], home["pet"]["hp"]), (75, 95))
        self.assertEqual(self.get(web, path).json["items"], self.call("GET", "ledger", token).json["items"])
        self.assertEqual(self.get(web, "/api/v1/pet-events").json["items"],
                         self.call("GET", "pet-events", token).json["items"])

    def test_remote_device_revocation_is_scoped_to_parent_account(self):
        owner = self.unlock(self.parent)["access_token"]
        child = self.unlock(self.kid)
        self.call("GET", "devices", child["access_token"], status=403)
        listed = self.call("GET", "devices", owner).json["items"]
        self.assertEqual(len(listed), 2)
        lost = next(row for row in listed if not row["current"])
        self.assertEqual(set(lost), {"id", "name", "current", "issued_at", "expires_at"})
        url = "devices/" + lost["id"]
        self.call("DELETE", url, child["access_token"], status=403)
        self.call("DELETE", "devices/" + str(ObjectId()), owner, status=404)
        self.call("DELETE", url, owner, status=204)
        self.call("GET", "session", child["access_token"], status=401)
        self.call("POST", "devices/refresh", child["refresh_token"], status=401)
        self.assertEqual(len(self.call("GET", "devices", owner).json["items"]), 1)

    def test_other_family_records_are_invisible(self):
        with self.app.app_context():
            second_account = self.root.accounts.insert_one({"username": "test-other-family"}).inserted_id
            other_family = create_family(second_account, "第二户", "Asia/Shanghai", "家长", "4567")
            other = family_db(other_family)
            other_id = create_kid(other, "家庭二", "🐰", "#123456", pin="7890")
            claim = other.quest_claims.insert_one({"kid_id": other_id, "status": "pending", "points": 10}).inserted_id
        parent = self.unlock(self.parent)["access_token"]
        self.call("GET", "parent/pending?kid_id=" + str(other_id), parent, status=404)
        self.call("POST", "devices/unlock", parent, {"member_id": str(other_id), "pin": "7890"}, status=401)
        self.call("POST", f"parent/kids/{other_id}/adjustments", parent,
                  {"delta": 1, "reason": "其他家庭"}, "other-family", 404)
        self.call("POST", f"parent/claims/{claim}/decision", parent, {"decision": "approve"}, "other-claim", 404)
        self.assertEqual(other.quest_claims.find_one({"_id": claim})["status"], "pending")
        self.assertEqual(other.transactions.count_documents({}), 0)
        self.assertEqual(self.db.api_commands.count_documents({}), 0)

    def test_cleared_family_binding_cannot_follow_a_reopened_family(self):
        pair = self.unlock(self.parent)
        # The operations console clears these bindings on family suspension.
        self.root.account_sessions.update_many({"family_id": self.family}, {
            "$unset": {"family_id": "", "uid": "", "auth_version": ""}})
        self.call("GET", "session", pair["access_token"], status=403)
        self.call("POST", "devices/refresh", pair["refresh_token"], status=403)
        self.call("POST", f"parent/kids/{self.kid}/adjustments", pair["access_token"],
                  {"delta": 1, "reason": "旧身份"}, "old-session", 403)
        self.assertEqual(self.db.transactions.count_documents({}), 0)
        self.call("DELETE", "devices/current", pair["access_token"], status=204)
