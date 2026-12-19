"""Acceptance tests for a family-scoped rollout on a disposable replica set."""
import csv
import io
import json
import re
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

from bson import ObjectId
from flask import request
from werkzeug.security import generate_password_hash

import test_multifamily as legacy
import test_phase17
from app import create_app
from app.db import family_db, registry
from app.families import create_family
from app.models import create_kid, now
from app.services.family_check import check_family

API = "/api/v1"


class ApiConfigTests(unittest.TestCase):
    def test_scope_is_explicit_and_independent_of_layout(self):
        fid = str(ObjectId())
        for mode, raw, enabled, allowed in (
            ("off", fid, False, None), ("unexpected", "", False, None),
            ("pilot", "", False, set()), ("pilot", f"{fid},invalid", False, set()),
            ("pilot", f" {fid.upper()}, {fid} ", True, {fid}),
            ("on", "", True, None), ("on", fid, True, {fid}), ("on", "invalid", False, set()),
        ):
            with self.subTest(mode=mode, raw=raw), patch.dict("os.environ", {
                "FAMILY_API_V1": mode, "FAMILY_API_V1_FAMILIES": raw, "MODERN_UI_FAMILIES": fid,
            }):
                app = legacy.app_for_test()
                self.addCleanup(app.extensions["mongo_client"].close)
                self.assertIs(app.config["FAMILY_API_V1"], enabled)
                self.assertEqual(app.config["FAMILY_API_V1_FAMILIES"], allowed)
                client = app.test_client()
                response = client.get(API + "/session/bootstrap", base_url=legacy.HOST)
                self.assertEqual(response.status_code, 200 if enabled else 404)
                self.assertTrue(response.cache_control.no_store)

    def test_off_short_circuits_before_access_and_unknown_routes_are_json(self):
        app = legacy.app_for_test()
        self.addCleanup(app.extensions["mongo_client"].close)
        app.config.update(FAMILY_API_V1=False, FAMILY_API_V1_FAMILIES=None)
        client = app.test_client()
        with client.session_transaction(base_url=legacy.HOST) as session:
            session["account_session"] = "test-device"
        with patch("app.families.registry", side_effect=AssertionError("unexpected database access")):
            for path, method in (("", "GET"), ("/session", "OPTIONS"), ("/session", "POST"),
                                 ("/session/login", "POST"), ("/no-route", "GET")):
                response = client.open(API + path, method=method, base_url=legacy.HOST)
                self.assertEqual(response.status_code, 404)
                self.assertEqual(response.json["error"]["code"], "not_found")
                self.assertTrue(response.cache_control.no_store)
            app.config["FAMILY_API_V1"] = True
            response = client.post(API + "/dashboard", base_url=legacy.HOST)
            self.assertEqual(response.status_code, 405)
            self.assertIn("GET", response.allow)
            self.assertEqual(response.json["error"]["code"], "method_not_allowed")
            self.assertEqual(client.get(API + "/no-route", base_url=legacy.HOST).json["error"]["code"], "not_found")


@unittest.skipUnless(legacy.URI, "Set QUESTLY_TEST_MONGO_URI to a disposable MongoDB replica set")
class FamilyApiAcceptance(unittest.TestCase):
    get = legacy.MultiFamilyTests.get
    post = legacy.MultiFamilyTests.post
    operator = test_phase17.Phase17Tests.operator
    tearDown = legacy.MultiFamilyTests.tearDown

    def setUp(self):
        legacy.MultiFamilyTests.setUp(self)
        with self.app.app_context():
            self.root = registry()
            self.account = self.root.accounts.insert_one({
                "username": "api-parent", "password_hash": generate_password_hash(legacy.PASSWORD),
            }).inserted_id
            self.fid = create_family(self.account, "试点", "Asia/Shanghai", "家长", "2468")
            self.parent = self.root.memberships.find_one({"account_id": self.account})["user_id"]
            self.db = family_db(self.fid)
            self.child = create_kid(self.db, "孩子", "🐶", "#004cb0", pin="4321", points=40,
                                    actor=self.db.users.find_one(self.parent))
        self.app.config.update(FAMILY_API_V1=True, FAMILY_API_V1_FAMILIES={str(self.fid)},
                               MODERN_UI_FAMILIES=set())

    def call(self, client, path, ctx=None, body=None, *, status=200, method=None, key=None):
        headers = {}
        if ctx:
            headers["X-CSRF-Token"] = ctx["csrf_token"]
            if ctx.get("scope"):
                headers["X-Questly-Scope"] = ctx["scope"]
        if key:
            headers["Idempotency-Key"] = key
        result = client.open(API + path, base_url=legacy.HOST, headers=headers, json=body,
                             method=method or ("GET" if body is None else "POST"))
        self.assertEqual(result.status_code, status, path)
        self.assertTrue(result.cache_control.no_store, path)
        return result

    def login(self, client, *, kid=False):
        bootstrap = self.call(client, "/session/bootstrap").json
        destination = self.call(client, "/session/login", bootstrap, {"identity": "api-parent", "password": legacy.PASSWORD}).json
        self.assertEqual(destination["next_action"], "select_member")
        self.assertIn("next", destination)
        locked = self.call(client, "/session").json
        self.assertIsNone(locked["member"])
        self.assertEqual(locked["children"], [])
        member = next(item for item in locked["available_members"] if item["name"] == ("孩子" if kid else "家长"))
        self.call(client, "/session/unlock", locked, {"member_id": member["id"], "pin": "4321" if kid else "2468"})
        return self.call(client, "/session").json

    def test_every_endpoint_from_two_independent_devices(self):
        seen = set()

        @self.app.after_request
        def record_success(response):
            if request.blueprint == "api_v1" and 200 <= response.status_code < 300:
                seen.add(request.endpoint)
            return response

        self.root.families.update_one({"_id": self.fid}, {"$set": {"analysis_policy": "free"}})
        self.db.quests.insert_one({"title": "阅读", "active": True, "points": 10, "repeat": "daily",
                                   "subtasks": [{"id": "page", "text": "读一页"}]})
        self.db.rewards.insert_many([
            {"title": "玩具", "active": True, "cost": 5, "stock_mode": "fixed", "stock": 1},
            {"title": "已下架", "active": False, "cost": 3},
            {"title": "共读", "active": True, "cost": 1, "stock_mode": "unlimited"},
        ])
        kid = self.app.test_client()
        parent = self.web
        p = self.login(parent)
        k = self.login(kid, kid=True)
        self.assertEqual(k["children"], [])
        self.assertEqual(p["children"], [{"id": str(self.child), "name": "孩子", "avatar": "🐶"}])
        kid_id = p["children"][0]["id"]
        scope = self.call(parent, "/session/renew", p, {"password": legacy.PASSWORD}).json["scope"]
        self.assertNotEqual(scope, p["scope"])
        p = self.call(parent, "/session").json
        self.assertEqual(scope, p["scope"])
        summary = self.call(kid, "/dashboard?days=30").json
        self.assertEqual(len(summary["trend"]), 30)
        rewards = {row["title"]: row for row in summary["rewards"]}
        self.assertEqual(set(rewards), {"玩具", "共读"})
        self.assertIsNone(rewards["共读"]["left"])
        reward = rewards["玩具"]
        self.assertEqual((reward["cost"], reward["left"], reward["sold_out"]), (5, 1, False))
        task = summary["tasks"][0]
        self.assertEqual(self.call(kid, "/me/quests").json["items"], summary["tasks"])
        self.assertEqual(self.call(kid, "/me/rewards").json["items"], summary["rewards"])
        path = f"/me/quests/{task['id']}"
        self.call(kid, path + "/steps/" + task["steps"][0]["id"], k,
                  {"completed": True, "progress_version": task["progress_version"]}, method="PUT")
        claimed = self.call(kid, path + "/claims", k, {"submit_note": "已读完"},
                            key="test-api-claim-0001", status=201).json["claim"]
        pending = self.call(parent, f"/parent/pending?kid_id={kid_id}").json["items"]
        self.assertEqual(pending[0]["id"], claimed["id"])
        # Compare the three persisted snapshots. MongoDB timestamps have millisecond precision.
        self.assertEqual(self.call(parent, f"/parent/claims/{claimed['id']}").json["claim"], pending[0])
        self.assertEqual(self.call(kid, "/me/claims?status=pending").json["items"], pending)
        self.call(parent, f"/parent/claims/{claimed['id']}/decision", p, {"decision": "approve"})
        adjustment = f"/parent/kids/{kid_id}/adjustments"
        body = {"delta": 2, "reason": "奖励"}
        for status in (201, 200):
            self.assertEqual(self.call(parent, adjustment, p, body, key="test-api-retry-0001",
                                       status=status).json["points"], 52)
        self.call(parent, adjustment, p, dict(body, delta=3), key="test-api-retry-0001", status=409)
        redeem = f"/me/rewards/{reward['id']}/redemptions"
        self.call(kid, redeem, k, {"quoted_cost": 4}, key="test-api-quote-0001", status=409)
        order = self.call(kid, redeem, k, {"quoted_cost": reward["cost"]}, key="test-api-order-0001",
                          status=201).json["redemption"]
        self.assertTrue(next(row for row in self.call(kid, "/dashboard").json["rewards"]
                             if row["id"] == reward["id"])["sold_out"])
        pending = self.call(parent, "/parent/pending?category=redemptions").json["items"][0]
        self.assertEqual(pending["id"], order["id"])
        self.assertEqual(self.call(parent, f"/parent/redemptions/{order['id']}").json["redemption"], pending)
        self.assertEqual(self.call(kid, "/me/redemptions?status=pending").json["items"], [pending])
        self.call(parent, f"/parent/redemptions/{order['id']}/decision", p,
                  {"decision": "reject", "quoted_refund": pending["charged_points"]})
        self.assertEqual(self.call(kid, "/ledger").json["items"][0]["balance_after"], 52)
        self.call(kid, "/pet-events")
        # The 40 opening points count towards net movement but not lifetime earnings.
        self.assertEqual(self.call(parent, "/parent/analysis").json["totals"]["net"], 52)
        self.assertEqual(self.call(kid, "/dashboard").json["child"]["lifetime_points"], 12)
        csv_data = self.call(parent, "/parent/exports?column=0&column=4", p,
                             {"format": "csv", "table": "ledger"}).get_data(as_text=True)
        rows = list(csv.reader(io.StringIO(csv_data.lstrip("\ufeff"))))
        self.assertEqual(rows[0], ["编号", "积分变动"])
        self.assertEqual(len(rows), 6)
        self.assertEqual(self.db.audit_logs.count_documents({"action": "family_data.exported", "status": "completed",
                                                           "source": "api", "row_count": 5}), 1)
        self.assertFalse(any(check_family(self.db).values()))
        inbox = self.call(kid, "/notifications").json
        self.assertGreater(inbox["unread"], 0)
        self.call(kid, "/notifications/"+inbox["items"][0]["id"]+"/read", k, {})
        self.call(kid, "/me/records/claim/"+claimed["id"])
        self.assertTrue(self.call(kid, "/operations/claim", key="test-api-claim-0001").json["recorded"])
        self.assertEqual(self.call(kid, "/wallet").json["net"], 52)
        reason = {"reason": "家庭规则调整"}
        for path in ("/parent/family", "/parent/points-rules"):
            data = self.call(parent, path).json
            self.call(parent, path, p, dict(data, **reason), method="PUT")
        self.call(parent, "/parent/members")
        member = self.call(parent, "/parent/members", p, dict(reason, name="小晴", pin="0123")).json
        self.call(parent, "/parent/members/"+member["id"], p,
                  dict(reason, version=member["version"], name="小雨"), method="PUT")
        for table, config in (("quests", dict(points=3, repeat="daily", times_per_period=2, assigned_to=[])),
                              ("rewards", dict(cost=4, stock_mode="fixed", stock=5))):
            path = "/parent/catalog/"+table
            data = dict(config, title="测试", **reason)
            item = self.call(parent, path, p, data).json
            self.call(parent, path)
            self.call(parent, path+"/"+item["id"], p, dict(data, version=item["version"]), method="PUT")
        pet = self.call(kid, "/pet").json
        self.call(parent, "/parent/kids/"+kid_id+"/pet", p, dict(reason, version=pet["version"],
                  action="adjust", delta=-2), method="PUT")
        self.call(kid, "/session/lock", k, {}, status=204)
        self.call(kid, "/dashboard", status=403)
        self.call(kid, "/session/logout", k, {}, status=204)
        self.call(kid, "/session", status=401)
        routes = {rule.endpoint for rule in self.app.url_map.iter_rules() if rule.endpoint.startswith("api_v1.")}
        self.assertEqual(len(routes), 42)
        self.assertEqual(seen, routes)

    def test_web_and_api_share_only_the_current_session_and_navigation_is_opt_in(self):
        self.login(self.web)
        self.app.config.update(MODERN_UI_FAMILIES=None, PARTIAL_NAVIGATION="all",
                               NATIVE_NAV_FAMILIES={str(self.fid)})
        app_ua = "QuestlyHarmony/1.0.28 QuestlyBuild/1000028 QuestlyHuaweiEmbed"

        def home(marker):
            return self.web.get("/parent/", base_url=legacy.HOST, headers={"User-Agent": app_ua + marker})

        for marker in ("", " QuestlyNav/2", " QuestlyNav/10"):
            self.assertNotIn(b"native-navigation.js", home(marker).data)
        pilot = home(" QuestlyNav/1")
        self.assertIn(b"native-navigation.js", pilot.data)
        self.assertIn(b"preview-bottom", pilot.data)
        self.app.config["NATIVE_NAV_FAMILIES"] = set()
        self.assertNotIn(b"native-navigation.js", home(" QuestlyNav/1").data)
        other = self.app.test_client()
        self.call(other, "/dashboard", status=401)
        ctx = self.call(self.web, "/session").json
        self.call(self.web, "/session/lock", ctx, {}, status=204)
        self.assertNotEqual(home(" QuestlyNav/1").status_code, 200)
        self.call(self.web, "/dashboard", status=403)
        self.call(self.web, "/session/logout", ctx, {}, status=204)
        self.call(self.web, "/session", status=401)

    def test_overview_is_bound_to_one_active_parent_session_and_pilot(self):
        ctx = self.login(self.web)
        app_ua = "QuestlyHarmony/1.0.28 QuestlyBuild/1000028 QuestlyNav/1 QuestlyHuaweiEmbed"
        self.app.config.update(MODERN_UI_FAMILIES=None, PARTIAL_NAVIGATION="all",
                               NATIVE_NAV_FAMILIES={str(self.fid)}, NATIVE_HOME_FAMILIES=set())

        def home(marker=" QuestlyHome/1"):
            return self.web.get("/parent/", base_url=legacy.HOST, headers={"User-Agent": app_ua + marker}).data

        def tag(path, client=None, lang="zh_CN"):
            client = client or self.web
            client.set_cookie("questly_locale", lang, domain="questly.test")
            return client.get(API + path, base_url=legacy.HOST,
                              headers={"X-Questly-Home": "1"}).headers.get("X-Questly-Home-Binding")

        self.assertNotIn(b"data-home-binding", home())
        self.assertIsNone(tag("/session"))
        self.app.config["NATIVE_HOME_FAMILIES"] = {str(self.fid)}
        for marker in ("", " QuestlyHome/10"):
            self.assertNotIn(b"data-home-binding", home(marker))
        page = home().decode()
        binding = re.search(r'data-home-binding="([a-f0-9]{64})"', page)[1]
        self.assertIn(f'data-home-child="{self.child}"', page)
        self.assertIn('data-home-days="7"', page)
        for path in ("/session", "/dashboard", "/parent/pending?category=redemptions"):
            self.assertEqual(tag(path), binding)
        self.assertNotIn("X-Questly-Home-Binding", self.call(self.web, "/session").headers)
        self.db.quests.insert_one({"title": "每周阅读", "active": True, "points": 5,
                                   "repeat": "weekly", "subtasks": []})
        self.assertNotIn("repeat", self.call(self.web, "/dashboard").json["tasks"][0])
        summary = self.web.get(API + "/dashboard", base_url=legacy.HOST, headers={"X-Questly-Home": "1"})
        self.assertEqual(summary.json["tasks"][0]["repeat"], "weekly")
        self.assertTrue(summary.cache_control.no_store)
        self.app.config["NATIVE_NAV_FAMILIES"] = set()
        self.assertIsNone(tag("/dashboard"))
        self.assertNotIn(b"data-home-binding", home())
        self.app.config["NATIVE_NAV_FAMILIES"] = {str(self.fid)}
        self.assertNotEqual(tag("/session", lang="en"), binding)
        other = self.app.test_client()
        self.login(other)
        self.assertNotEqual(tag("/session", other), binding)
        child = self.app.test_client()
        self.login(child, kid=True)
        self.assertIsNone(tag("/session", child))
        self.call(self.web, "/session/lock", ctx, {}, status=204)
        self.assertIsNone(tag("/session"))
        self.assertIsNone(tag("/dashboard"))

    def test_concurrent_reviews_have_one_receipt_and_one_pet_change(self):
        self.db.pets.update_one({"kid_id": self.child, "is_active": True}, {"$set": {"hp": 70}})
        task = self.db.quests.insert_one({"title": "阅读", "active": True, "points": 10,
                                          "repeat": "daily", "subtasks": []}).inserted_id
        kid = self.app.test_client()
        ctx = self.login(kid, kid=True)
        claim = self.call(kid, f"/me/quests/{task}/claims", ctx, {},
                          key="test-concurrent-review-1", status=201).json["claim"]
        clients = [self.app.test_client(), self.app.test_client()]
        parents = [(client, self.login(client)) for client in clients]
        gate = Barrier(2, timeout=10)
        path = f"/parent/claims/{claim['id']}"

        def approve(pair):
            client, session = pair
            gate.wait()
            result = self.call(client, path + "/decision", session, {"decision": "approve"})
            return result.json["claim"]["transaction_id"]

        with ThreadPoolExecutor(max_workers=2) as pool:
            receipts = list(pool.map(approve, parents))
        self.assertTrue(receipts[0])
        self.assertEqual(receipts[0], receipts[1])
        self.assertEqual(self.call(clients[0], path).json["claim"]["status"], "approved")
        self.assertEqual(self.call(kid, "/me/claims").json["items"][0]["transaction_id"], receipts[0])
        for client in (kid, clients[1]):
            overview = self.call(client, f"/dashboard?kid_id={self.child}&days=7").json
            self.assertEqual((overview["child"]["points"], overview["pet"]["hp"]), (50, 80))
        events = self.call(kid, "/pet-events").json["items"]
        self.assertEqual(sum(row["transaction_id"] == receipts[0] for row in events), 1)
        ledger = self.call(kid, "/ledger").json["items"]
        self.assertEqual([row["delta"] for row in ledger if row["id"] == receipts[0]], [10])

    def test_catalog_version_and_visibility(self):
        c = self.web
        ctx = self.login(c, kid=True)
        self.assertIn("my_claims", ctx["capabilities"])
        self.assertNotIn("claim_detail", ctx["capabilities"])
        version = self.call(c, "/dashboard").json["content_version"]
        self.assertEqual(version, self.call(c, "/dashboard?days=7").json["content_version"])
        self.assertNotEqual(version, self.call(c, "/dashboard?days=30").json["content_version"])
        for i in range(4):
            self.db.quests.insert_one(dict(title=f"task{i}", active=i!=3, repeat="daily", points=1,
                                           assigned_to=[self.parent] if i==2 else []))
            self.db.rewards.insert_one(dict(title=f"gift{i}", active=i!=3, cost=1, stock_mode="fixed", stock=i))
        self.assertNotEqual(version, self.call(c,"/dashboard").json["content_version"])
        for name, query in [("quests","state=open&q=TASK"),("rewards","availability=available")]:
            url = f"/me/{name}?limit=1&{query}"
            first = self.call(c, url).json
            self.assertEqual(len(first["items"]),1)
            second = self.call(c, url+"&before="+first["next_cursor"]).json
            self.assertEqual(len(second["items"]),1)
            self.assertIsNone(second["next_cursor"])
            self.assertNotEqual(first["items"][0]["id"],second["items"][0]["id"])
            self.call(c, url+"&before="+str(self.parent), status=404)
        self.assertEqual(self.call(c, "/me/rewards?availability=sold_out").json["items"][0]["title"], "gift0")
        for path in ("quests", "rewards", "claims", "redemptions"):
            for query in ("limit=0","limit=1&limit=2","before=no","kid_id="+str(self.child)):
                self.call(c, "/me/"+path+"?"+query, status=422)
        self.call(c,"/me/quests?state=unknown",status=422)
        self.call(c,"/me/rewards?availability=unknown",status=422)
        self.call(c,"/me/claims?status=unknown",status=422)
        self.call(c,"/me/redemptions?status=unknown",status=422)

    def test_self_history_and_parent_access(self):
        kid = self.app.test_client()
        self.login(kid, kid=True)
        self.login(self.web)
        from app.models import now
        for name, table in [("claims", self.db.quest_claims), ("redemptions", self.db.redemptions)]:
            stamp = now()
            first, second, foreign = table.insert_many([
                dict(kid_id=child, created_at=stamp, status="pending", cost=1, points=1, seq=seq)
                for seq, child in enumerate((self.child, self.child, self.parent))]).inserted_ids
            url = "/me/"+name
            page = self.call(kid, url+"?limit=1").json
            self.assertEqual(page["next_cursor"],str(second))
            self.assertEqual(self.call(kid,url+"?before="+str(second)).json["items"][0]["id"],str(first))
            self.assertEqual(self.call(kid,url+"?status=approved").json["items"],[])
            self.call(kid,url+"?before="+str(foreign),status=404)
            self.call(self.web,url,status=403)
            detail="/parent/"+name+"/"
            self.call(kid,detail+str(first),status=403)
            self.call(self.web,detail+str(self.child),status=404)
            self.call(self.web,detail+str(first)+"?kid_id=not-a-user",status=422)
            self.assertEqual(self.call(self.web,detail+str(first)).json[name[:-1]]["id"],str(first))
        self.call(self.web, "/me/quests", status=403)
        self.call(self.web, "/me/rewards", status=403)

    def test_periodic_rewards_respect_selected_child_and_shared_stock(self):
        with self.app.app_context():
            sibling = create_kid(self.db, "另一位孩子", "🐱", "#004cb0", pin="1234")
        self.db.rewards.insert_many([
            {"title": scope, "active": True, "cost": 1, "stock_mode": "periodic",
             "stock_period": "monthly", "stock_limit": 1, "stock_scope": scope}
            for scope in ("child", "family")
        ])
        self.login(self.web)
        kid = self.app.test_client()
        session = self.login(kid, kid=True)
        available = self.call(kid, "/dashboard").json["rewards"]
        self.assertEqual(len(available), 2)
        for row in available:
            self.call(kid, f"/me/rewards/{row['id']}/redemptions", session, {"quoted_cost": row["cost"]},
                      key="test-api-periodic-" + row["title"], status=201)
        for child, expected in ((self.child, 0), (sibling, 1)):
            rows = self.call(self.web, f"/dashboard?kid_id={child}").json["rewards"]
            self.assertEqual({row["title"]: row["left"] for row in rows}, {"child": expected, "family": 0})
        self.call(kid, f"/dashboard?kid_id={sibling}", status=404)

    def test_rollout_and_rollback_with_live_web_cookie(self):
        def restart(mode, ids):
            config = {key: self.app.config[key] for key in (
                "SECRET_KEY", "PUBLIC_ORIGIN", "MONGO_URI", "MONGO_DB", "TESTING",
            )}
            app = create_app(dict(config, FAMILY_API_V1=mode, FAMILY_API_V1_FAMILIES=ids))
            self.addCleanup(app.extensions["mongo_client"].close)
            cookie = self.web.get_cookie(app.config["SESSION_COOKIE_NAME"], domain="questly.test")
            client = app.test_client()
            client.set_cookie(cookie.key, cookie.value, domain="questly.test")
            return client

        parent = self.login(self.web)
        for mode, ids in (("pilot", str(ObjectId())), ("off", str(self.fid)), ("pilot", "")):
            client = restart(mode, ids)
            self.call(client, "/session", status=404)
            self.call(client, f"/parent/kids/{self.child}/adjustments", parent, {"delta": 1, "reason": "测试"},
                      key="test-off-adjustment", status=404)
            self.assertEqual(self.get(client, "/parent/family").status_code, 200)
        client = restart("pilot", str(self.fid))
        self.assertEqual(self.call(client, "/session").json["member"]["id"], str(self.parent))
        self.assertEqual(self.call(client, "/dashboard").json["child"]["points"], 40)
        self.assertEqual(self.db.transactions.count_documents({}), 1)

    def test_nonpilot_does_not_create_sessions_and_scope_is_checked_again(self):
        self.app.config.update(FAMILY_API_V1_FAMILIES={str(ObjectId())}, MODERN_UI_FAMILIES={str(self.fid)})
        token = self.call(self.web, "/session/bootstrap").json
        response = self.call(self.web, "/session/login", token, {"identity": "api-parent", "password": legacy.PASSWORD},
                             status=401)
        self.assertEqual(response.json["error"]["code"], "sign_in_failed")
        self.assertEqual(self.root.account_sessions.count_documents({}), 0)
        self.app.config["FAMILY_API_V1_FAMILIES"] = {str(self.fid)}
        parent = self.login(self.web)
        self.root.families.update_one({"_id": self.fid}, {"$set": {"status": "frozen"}})
        self.call(self.web, "/session", status=404)
        self.root.families.update_one({"_id": self.fid}, {"$set": {"status": "active"}})
        self.call(self.web, "/dashboard")
        self.root.memberships.update_one({"account_id": self.account}, {"$set": {"status": "left"}})
        self.call(self.web, "/parent/exports", parent, {"format": "json"}, status=404)
        self.assertEqual(self.db.audit_logs.count_documents({"action": "family_data.exported"}), 0)

    def test_disabled_child_disappears_and_cannot_receive_new_adjustments(self):
        parent = self.login(self.web)
        kid = self.app.test_client()
        self.login(kid, kid=True)
        self.db.users.update_one({"_id": self.child}, {"$set": {"status": "inactive"}})
        self.assertEqual(self.call(self.web, "/session").json["children"], [])
        self.assertEqual(self.call(self.web, "/dashboard").json["rewards"], [])
        self.assertIsNone(self.call(kid, "/session").json["member"])
        self.call(kid, "/dashboard", status=403)
        for path in ("/dashboard", "/ledger", "/pet-events", "/parent/pending"):
            self.call(self.web, path + f"?kid_id={self.child}", status=404)
        self.call(self.web, f"/parent/kids/{self.child}/adjustments", parent, {"delta": 1, "reason": "测试"},
                  key="test-disabled-adjustment", status=404)
        self.assertEqual(self.db.users.find_one(self.child)["points"], 40)

    def test_invalid_filters_and_partial_column_lists_are_not_broadened(self):
        parent = self.login(self.web)
        self.root.families.update_one({"_id": self.fid}, {"$set": {"analysis_policy": "free"}})
        body = {"format": "csv", "table": "ledger"}
        for args in ("column=", "column=0&column=100", "column=-1", "column=xyz", "columns=0", "column[]=0"):
            self.call(self.web, "/parent/exports?" + args, parent, body, status=422)
        self.call(self.web, "/parent/exports", parent, dict(body, columns=[0]), status=422)
        self.call(self.web, "/parent/exports", parent, dict(body, format="json"), status=422)
        self.call(self.web, "/parent/exports?column=0", parent, {"format": "json"}, status=422)
        self.assertEqual(self.db.audit_logs.count_documents({"action": "family_data.exported"}), 0)
        self.call(self.web, f"/ledger?kid_id={self.child}&q=" + "x" * 121, status=422)
        self.call(self.web, "/dashboard?days=0", status=422)
        self.call(self.web, "/parent/pending?limit=101", status=422)
        self.call(self.web, "/parent/pending?before=invalid", status=422)

    def test_pending_cursor_belongs_to_the_live_filtered_queue(self):
        self.login(self.web)
        stamp = now()
        for category, collection in (("claims", self.db.quest_claims), ("redemptions", self.db.redemptions)):
            with self.subTest(category=category):
                ref = "quest_id" if category == "claims" else "reward_id"
                docs = [{ref: ObjectId(), "kid_id": self.child, "created_at": stamp, "status": "pending",
                         "cost": 1} for _ in range(2)]
                first, second = collection.insert_many(docs).inserted_ids
                path = f"/parent/pending?category={category}&limit=1&kid_id={self.child}"
                page = self.call(self.web, path).json
                self.assertEqual(page["next_cursor"], str(first))
                after = path + "&before=" + page["next_cursor"]
                last = self.call(self.web, after).json
                self.assertEqual(last["items"][0]["id"], str(second))
                self.assertIsNone(last["next_cursor"])
                collection.update_one({"_id": first}, {"$set": {"status": "approved"}})
                self.call(self.web, after, status=404)
                self.assertEqual(self.call(self.web, path).json["items"][0]["id"], str(second))

    def test_ops_reports_effective_scope_without_showing_ids(self):
        admin = self.operator()
        for enabled, allowed, label in (
            (True, {str(self.fid)}, "名单中共 1 个家庭"), (False, set(), "名单为空或格式有误"),
            (False, None, "接口已关闭"), (True, None, "已对全部家庭开放"),
        ):
            self.app.config.update(FAMILY_API_V1=enabled, FAMILY_API_V1_FAMILIES=allowed)
            page = self.get(admin, "/ops?section=configuration").get_data(as_text=True)
            self.assertIn("家庭 API v1", page)
            self.assertIn(label, page)
            self.assertNotIn(str(self.fid), page)

    def test_read_only_deployment_check_validates_eligible_families(self):
        runner = self.app.test_cli_runner()
        command = ["family-api-status", "--expect"]
        result = runner.invoke(args=command + ["pilot"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(json.loads(result.output), {"mode": "pilot", "configured": 1, "eligible": 1, "routes": 42})
        self.assertNotEqual(runner.invoke(args=command + ["off"]).exit_code, 0)
        self.root.families.update_one({"_id": self.fid}, {"$set": {"status": "archived"}})
        result = runner.invoke(args=command + ["pilot"])
        self.assertNotEqual(result.exit_code, 0)
        self.assertNotIn(str(self.fid), result.output)
        self.app.config.update(FAMILY_API_V1=False, FAMILY_API_V1_FAMILIES=None)
        self.assertEqual(runner.invoke(args=command + ["off"]).exit_code, 0)
