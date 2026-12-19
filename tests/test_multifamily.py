import csv
import io
import json
import os
import re
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, unquote, urlsplit
from unittest.mock import Mock, patch
from zipfile import ZipFile

from bson import ObjectId
from flask import g
from werkzeug.security import generate_password_hash

from app import create_app
from app import huawei
from app.version import HARMONY_RELEASES, RELEASE_NOTES, VERSION_LABEL, __version__
from app.db import family_db, registry
from app.families import pin_fields, token_key
from app.models import now, period_key
from app.views.partial import preview_layout
from app.huawei import (QUICK_LOGIN, TOKEN, TOKEN_INFO, HuaweiIdentity, QuickLoginError,
                        verified_identity, verified_quick_identity)


HOST = "https://questly.test"
URI = os.environ.get("QUESTLY_TEST_MONGO_URI")
PASSWORD = "test-only-family-password"


def app_for_test():
    return create_app({
        "TESTING": True, "SECRET_KEY": "test-only" * 8,
        "MONGO_URI": URI or "mongodb://localhost:27017",
        "MONGO_DB": "questly_test_" + str(ObjectId())[-12:],
        "PUBLIC_ORIGIN": HOST, "HUAWEI_APP_ID": "ark-app", "HUAWEI_APP_SECRET": "test",
        "HUAWEI_WEB_ID": "web-app", "HUAWEI_WEB_SECRET": "test",
    })


class LayoutConfigTests(unittest.TestCase):
    def test_relative_time_in_family_timezone(self):
        from zoneinfo import ZoneInfo
        from app import _relative_time
        tz = ZoneInfo("Asia/Shanghai")
        ref = datetime(2026, 12, 16, 0, 20, tzinfo=tz)
        for delta, expected in [(timedelta(seconds=45), "刚刚"), (timedelta(minutes=35), "35 分钟前"),
                                (timedelta(hours=1), "昨天"), (timedelta(days=6), "6 天前"),
                                (timedelta(days=7), "1 周前"), (timedelta(days=29), "4 周前"),
                                (timedelta(days=30), "1 个月前"), (timedelta(days=365), "1 年前")]:
            self.assertEqual(_relative_time(ref - delta, ref, True), expected)
        self.assertEqual(_relative_time(ref, ref.replace(hour=3), True), "今天")
        self.assertEqual(_relative_time(ref.replace(year=2023), ref, True), "3 年前")
        self.assertEqual(_relative_time(ref.replace(year=2023, day=15), ref, True), "2023年12月15日 00:20")
        self.assertEqual(_relative_time(ref.replace(year=2027), ref, True), "2027年12月16日 00:20")
        self.assertEqual(_relative_time(ref.replace(day=15), ref, False), "yesterday")
        self.assertEqual(_relative_time(ref.replace(month=1, day=31), ref.replace(month=2, day=28), True), "1 个月前")

    def test_family_layout_defaults_and_rollback(self):
        fid = ObjectId()
        for raw, expected in ((None, True), ("", True), (" all ", True), ("off", False),
                              (str(ObjectId()), False), (f"{ObjectId()}, {str(fid).upper()}", True)):
            with self.subTest(raw=raw), patch.dict(os.environ):
                if raw is None:
                    os.environ.pop("MODERN_UI_FAMILIES", None)
                else:
                    os.environ["MODERN_UI_FAMILIES"] = raw
                app = app_for_test()
                self.addCleanup(app.extensions["mongo_client"].close)
                for path in ("/parent/", "/me/", "/membership", "/login", "/who"):
                    with app.test_request_context(path, base_url=HOST):
                        self.assertFalse(preview_layout())
                        g.user = {"role": "kid" if path == "/me/" else "parent"}
                        self.assertFalse(preview_layout())
                        g.family_id = fid
                        self.assertEqual(preview_layout(), expected and path not in ("/login", "/who"), path)


class LoginProviderTests(unittest.TestCase):
    def test_quick_login_verifies_the_provider_code_server_side(self):
        app = app_for_test()
        self.addCleanup(app.extensions["mongo_client"].close)
        with app.app_context(), patch("app.huawei._post", return_value={
            "unionId": "verified-union", "openId": "verified-open", "phoneNumber": "008613800138000",
            "phoneNumberValid": 1,
        }) as provider:
            self.assertEqual(verified_quick_identity("quick-code"), HuaweiIdentity(
                "verified-union", phone="+8613800138000", phone_verified=True))
            provider.assert_called_once_with(QUICK_LOGIN, {
                "code": "quick-code", "clientId": "ark-app", "clientSecret": "test",
            }, as_json=True)
        with app.app_context(), patch("app.huawei._post", return_value={"resultCode": 60180007}):
            with self.assertRaises(QuickLoginError) as failure:
                verified_quick_identity("quick-code")
            self.assertEqual(failure.exception.code, 60180007)

    def test_quick_login_permission_failure_has_no_handoff(self):
        app = app_for_test()
        self.addCleanup(app.extensions["mongo_client"].close)
        with patch("app.views.cloud.registry"), patch("app.views.cloud._rate_limited", return_value=False), \
             patch("app.views.cloud.huawei.verified_quick_identity", side_effect=QuickLoginError(60180007)):
            response = app.test_client().post(
                "/auth/huawei/app/exchange", base_url=HOST, json={"flow": "quick", "code": "quick-code"},
            )
        self.assertEqual(response.status_code, 401)
        self.assertIn("权限", response.json["error"])
        self.assertNotIn("ticket", response.json)

    def test_identity_is_looked_up_on_server_and_checked_against_client(self):
        app = app_for_test()
        self.addCleanup(app.extensions["mongo_client"].close)
        replies = [{"access_token": "provider-access"}, {"client_id": "ark-app", "type": 0,
                                                         "open_id": "open", "union_id": "verified"}]
        with app.app_context(), patch("app.huawei._post", side_effect=replies) as provider:
            self.assertEqual(verified_identity("provider-code", "APP"), HuaweiIdentity("verified"))
            self.assertEqual(provider.call_args_list[0].args[0], TOKEN)
            self.assertNotIn("redirect_uri", provider.call_args_list[0].args[1])
            self.assertEqual(provider.call_args_list[1].args[0], TOKEN_INFO)
        with app.app_context(), patch("app.huawei._post", side_effect=replies):
            with self.assertRaises(ValueError):
                verified_identity("provider-code", "WEB")

    def test_huawei_contact_claims_must_match_the_verified_identity(self):
        from cryptography.hazmat.primitives.asymmetric import rsa
        from jwt import encode

        app = app_for_test()
        self.addCleanup(app.extensions["mongo_client"].close)
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        token = encode({"iss": huawei.ISSUER, "aud": "web-app", "sub": "different-union",
                        "exp": int(time.time()) + 30, "iat": int(time.time()), "email": "other@example.test"},
                       key, algorithm="PS256", headers={"kid": "test-key"})
        identity = {"client_id": "web-app", "open_id": "real-open", "union_id": "real-union"}
        granted = {"access_token": "access", "scope": "openid email phone", "id_token": token}
        with app.app_context(), patch.object(huawei.SIGNING_KEYS, "get_signing_key_from_jwt", return_value=Mock(key=key.public_key())):
            for subject, phone in (("different-union", ""), ("real-union", "+8613900139000")):
                details = {"openID": "real-open", "unionID": subject, "mobileNumber": "008613900139000"}
                with patch("app.huawei._post", side_effect=[granted, identity, details]):
                    self.assertEqual(verified_identity("provider-code", "WEB"), HuaweiIdentity("real-union", phone=phone))

    def test_logged_out_pages_compile_and_obsolete_access_routes_are_gone(self):
        app = app_for_test()
        self.addCleanup(app.extensions["mongo_client"].close)
        client = app.test_client()
        self.assertEqual(client.get("/who", base_url=HOST).location, "/login")
        login = client.get("/login", base_url=HOST)
        self.assertIn('name="identity"', login.get_data(as_text=True))
        self.assertIn("使用华为账号登录", login.get_data(as_text=True))
        self.assertNotIn("user-scalable=no", login.get_data(as_text=True))
        harmony_login = client.get("/login", base_url=HOST, headers={"User-Agent": "QuestlyHarmony"})
        self.assertIn('name="identity"', harmony_login.get_data(as_text=True))
        self.assertNotIn("使用华为账号登录", harmony_login.get_data(as_text=True))
        self.assertIn("maximum-scale=1, user-scalable=no", harmony_login.get_data(as_text=True))
        self.assertNotIn("questly-huawei-login", harmony_login.get_data(as_text=True))
        embedded = client.get("/login", base_url=HOST,
                              headers={"User-Agent": "QuestlyHarmony QuestlyHuaweiEmbed"}).get_data(as_text=True)
        login_card = re.search(r'<section class="card card--form">(.*?)</section>', embedded, re.DOTALL)
        self.assertIsNotNone(login_card)
        self.assertRegex(login_card[1], r'(?s)</form>.*?<embed id="questly-huawei-login"')
        self.assertIn('type="native/questly-huawei-login"', login_card[1])
        self.assertIn("width:100%;height:46px", login_card[1])
        self.assertNotIn('action="/auth/huawei/web"', embedded)
        self.assertIn('href="/forgot-password"', embedded)
        for path in ("/device", "/disconnect", "/families", "/families/join",
                     "/family/access", "/auth/huawei/confirm"):
            self.assertEqual(client.get(path, base_url=HOST).status_code, 404, path)
        self.assertEqual(client.get("/auth/huawei/callback?state=unexpected", base_url=HOST).status_code, 400)
        with app.app_context():
            for template in app.jinja_env.list_templates():
                app.jinja_env.get_template(template)


@unittest.skipUnless(URI, "Set QUESTLY_TEST_MONGO_URI to a disposable MongoDB replica set")
class MultiFamilyTests(unittest.TestCase):
    def setUp(self):
        self.app = app_for_test()
        self.web = self.app.test_client()

    def tearDown(self):
        client = self.app.extensions["mongo_client"]
        prefix = self.app.config["MONGO_DB"]
        for name in client.list_database_names():
            if name == prefix or name.startswith(prefix + "_"):
                client.drop_database(name)
        client.close()

    def get(self, client, path):
        return client.get(path, base_url=HOST)

    def post(self, client, path, page, **data):
        html = self.get(client, page).get_data(as_text=True)
        self.assertRegex(html, r'name="_csrf" value="[^"]+"', page)
        data["_csrf"] = re.search(r'name="_csrf" value="([^"]+)"', html)[1]
        return client.post(path, data=data, base_url=HOST)

    def huawei(self, client, union_id, **contacts):
        response = self.post(client, "/auth/huawei/web", "/login")
        state = parse_qs(urlsplit(response.location).query)["state"][0]
        with patch("app.views.cloud.huawei.verified_identity", return_value=HuaweiIdentity(union_id, **contacts)):
            return self.get(client, f"/auth/huawei/callback?state={state}&code=verified")

    def onboard(self, client, username, **contacts):
        self.assertEqual(self.huawei(client, username).location, "/account/setup")
        self.assertEqual(self.get(client, "/who").location, "/account/setup")
        self.signup_count = getattr(self, "signup_count", 0) + 1
        contacts.setdefault("phone", f"1380000{self.signup_count:04d}")
        contacts.setdefault("email", f"{username}@example.test")
        result = self.post(client, "/account/setup", "/account/setup",
                           password=PASSWORD, confirm_password=PASSWORD, **contacts)
        self.assertEqual(result.location, "/who")
        self.assertEqual(self.post(client, "/parent/account", "/parent/account",
                                   action="username", username=username).location, "/parent/account")

    def create_family(self, client, username, name):
        result = self.post(client, "/who/family", "/who",
                           name=name, display_name=name + "家长", pin="904321", timezone="Asia/Shanghai")
        self.assertEqual(result.location, "/who")
        with self.app.app_context():
            root = registry()
            account = root.accounts.find_one({"username": username})
            return root.memberships.find_one({"account_id": account["_id"]})

    def unlock(self, client, user_id, pin, **fields):
        path = f"/hi/{user_id}"
        return self.post(client, path, path, pin=pin, **fields)

    def test_family_api_uses_live_member_scope_and_shared_transactions(self):
        root_url = "/api/v1"
        self.assertEqual(self.get(self.web, root_url + "/session").status_code, 404)
        self.app.config["FAMILY_API_V1"] = True
        self.assertEqual(self.get(self.web, root_url + "/session").status_code, 401)
        self.onboard(self.web, "family-api")
        owner = self.create_family(self.web, "family-api", "接口之家")
        locked = self.get(self.web, root_url + "/session").json
        self.assertIsNone(locked["member"])
        self.assertEqual(self.get(self.web, root_url + "/dashboard").status_code, 403)
        self.unlock(self.web, owner["user_id"], "904321")
        self.app.config["MODERN_UI_FAMILIES"] = {str(owner["family_id"])}
        self.post(self.web, "/parent/family/kids", "/parent/family", name="小甲", pin="4321")
        self.post(self.web, "/parent/family/kids", "/parent/family", name="小乙", pin="4322")
        with self.app.app_context():
            db = family_db(owner["family_id"])
            child = db.users.find_one({"name": "小甲"})
            sibling = db.users.find_one({"name": "小乙"})
            task = db.quests.insert_one({
                "title": "阅读", "active": True, "points": 10, "repeat": "daily",
                "subtasks": [{"id": "page", "text": "读一页"}],
            }).inserted_id
            reward = db.rewards.insert_one({"title": "玩具", "active": True, "cost": 5,
                                             "stock_mode": "fixed", "stock": 1}).inserted_id

        kid = self.app.test_client()
        self.post(kid, "/login", "/login", identity="family-api", password=PASSWORD)
        self.unlock(kid, child["_id"], "4321")
        kid_session = self.get(kid, root_url + "/session").json
        parent_session = self.get(self.web, root_url + "/session").json

        def call(client, identity, method, path, body, request_key=""):
            return client.open(
                root_url + path, base_url=HOST, method=method, json=body,
                headers={"X-CSRF-Token": identity["csrf_token"], "X-Questly-Scope": identity["scope"],
                         "Idempotency-Key": request_key},
            )

        # A restrictive manual cap must not block quest awards, redemptions or refunds.
        with self.app.app_context():
            db.family_settings.update_one({"_id": "family"}, {"$set": {"points_rules.max_manual_delta": 2}})
        kid_dashboard = self.get(kid, root_url + "/dashboard").json
        self.assertIsNone(kid_dashboard["trend"])
        home = self.get(kid, "/me/").get_data(as_text=True)
        self.assertNotIn("今日任务进度", home)
        self.assertIn('class="card trend"', home)
        self.assertEqual(home.count('class="dot"'), 7)
        self.assertEqual(self.get(kid, root_url + f"/ledger?kid_id={sibling['_id']}").status_code, 404)
        self.assertEqual(self.get(self.web, root_url + "/parent/analysis").status_code, 403)
        step_url = f"/me/quests/{task}/steps/page"
        version = kid_dashboard["tasks"][0]["progress_version"]
        state = {"completed": True, "progress_version": version}
        self.assertEqual(kid.put(root_url + step_url, base_url=HOST, json=state).json["error"]["code"], "invalid_csrf")
        self.assertEqual(kid.put(root_url + step_url, base_url=HOST, json=state,
                                 headers={"X-CSRF-Token": "é"}).status_code, 400)
        step = call(kid, kid_session, "PUT", step_url, state)
        self.assertEqual(step.json["completed_steps"], ["page"])
        self.assertNotEqual(step.json["progress_version"], version)
        self.assertEqual(call(kid, kid_session, "PUT", step_url, dict(state, completed=False)).status_code, 409)
        claim_url = f"/me/quests/{task}/claims"
        claim_key = "test-api-claim-0001"
        result = call(kid, kid_session, "POST", claim_url, {"submit_note": "完成一页"}, claim_key)
        self.assertEqual(result.status_code, 201)
        claim = result.json["claim"]
        self.assertEqual(call(kid, kid_session, "POST", claim_url, {"submit_note": "完成一页"}, claim_key).status_code, 200)
        self.assertEqual(call(kid, kid_session, "POST", claim_url, {"submit_note": "改写"}, claim_key).status_code, 409)
        self.assertEqual(self.get(self.web, root_url + "/parent/pending").json["items"][0]["id"], claim["id"])
        self.assertEqual(self.get(kid, root_url + "/parent/pending").status_code, 403)

        review = call(self.web, parent_session, "POST", f"/parent/claims/{claim['id']}/decision",
                      {"decision": "approve", "review_note": "再接再厉"})
        self.assertEqual(review.json["claim"]["review_note"], "再接再厉")
        ledger = self.get(kid, root_url + "/ledger").json["items"]
        self.assertEqual([row["delta"] for row in ledger], [10])
        self.assertEqual(ledger[0]["id"], review.json["claim"]["transaction_id"])
        self.assertIn(ledger[0]["id"], self.get(kid, "/me/").get_data(as_text=True))
        self.assertIn("再接再厉", self.get(kid, "/me/news").get_data(as_text=True))
        pet_events = self.get(kid, root_url + "/pet-events").json["items"]
        self.assertEqual(pet_events[0]["transaction_id"], ledger[0]["id"])

        order_url = f"/me/rewards/{reward}/redemptions"
        order_key = "test-api-order-0001"
        order = call(kid, kid_session, "POST", order_url, {"quoted_cost": 5}, order_key)
        self.assertEqual(order.status_code, 201)
        self.assertEqual(call(kid, kid_session, "POST", order_url, {"quoted_cost": 6}, order_key).status_code, 409)
        refund = f"/parent/redemptions/{order.json['redemption']['id']}/decision"
        self.assertEqual(order.json["redemption"]["charged_points"], 5)
        queue = root_url + "/parent/pending?category=redemptions"
        self.assertEqual(self.get(self.web, queue).json["items"][0]["charged_points"], 5)
        for quote in (0, True, "5", None):
            self.assertEqual(call(self.web, parent_session, "POST", refund,
                                  {"decision": "reject", "quoted_refund": quote}).status_code, 422)
        wrong = {"decision": "reject", "quoted_refund": 6}
        self.assertEqual(call(self.web, parent_session, "POST", refund, wrong).status_code, 409)
        self.assertEqual(len(self.get(self.web, queue).json["items"]), 1)
        for body in ({"decision": "reject", "quoted_refund": 5}, {"decision": "reject"}):
            self.assertEqual(call(self.web, parent_session, "POST", refund, body).json["redemption"]["refund_amount"], 5)
        self.assertEqual(call(self.web, parent_session, "POST", refund, wrong).status_code, 409)
        for path in ("/ledger?kind=unknown", "/ledger?limit=0", "/ledger?limit=101",
                     "/pet-events?type=missing", "/pet-events?before=bad", "/ledger?before="):
            self.assertEqual(self.get(kid, root_url + path).status_code, 422, path)
        for path in ("/parent/pending?category=invalid", "/parent/pending?limit=one", "/parent/pending?before=x"):
            self.assertEqual(self.get(self.web, root_url + path).status_code, 422, path)
        for path in ("/ledger", "/pet-events"):
            self.assertEqual(self.get(kid, root_url + path + "?before=" + str(ObjectId())).status_code, 404)
        self.assertEqual(self.get(kid, root_url + "/ledger?kind=refund&before=" + ledger[0]["id"]).status_code, 404)
        page = self.get(kid, root_url + "/ledger?limit=1").json
        more = self.get(kid, root_url + "/ledger?limit=1&before=" + page["next_cursor"]).json
        self.assertEqual([page["items"][0]["delta"], more["items"][0]["delta"]], [5, -5])
        adjustment = f"/parent/kids/{child['_id']}/adjustments"
        for value in (3, -3, 0, 1.2, "1", True, None):
            invalid = call(self.web, parent_session, "POST", adjustment,
                           {"delta": value, "reason": "测试上限"}, "test-api-too-large")
            self.assertEqual(invalid.status_code, 422)
        amount = {"delta": -2, "reason": "测试扣分"}
        self.assertEqual(call(self.web, parent_session, "POST", adjustment, amount, "test-api-adjustment").json["points"], 8)
        self.assertEqual(call(self.web, parent_session, "POST", adjustment, amount, "test-api-adjustment").status_code, 200)

        with self.app.app_context():
            registry().families.update_one({"_id": owner["family_id"]}, {"$set": {"analysis_policy": "free"}})
        self.assertEqual(self.get(self.web, root_url + "/parent/analysis").json["totals"]["net"], 8)
        self.assertEqual(len(self.get(kid, root_url + "/dashboard").json["trend"]), 7)
        self.assertEqual(self.get(kid, root_url + "/parent/analysis").status_code, 403)
        output = call(self.web, parent_session, "POST", "/parent/exports?column=0&column=4", {"format": "csv", "table": "ledger"})
        self.assertEqual(output.status_code, 200)
        self.assertEqual(next(csv.reader(io.StringIO(output.get_data(as_text=True).lstrip("\ufeff")))), ["编号", "积分变动"])
        with self.app.app_context():
            audit = db.audit_logs.find_one({"action": "family_data.exported"})
            self.assertEqual((audit["status"], audit["row_count"], audit["actor_id"]),
                             ("completed", 4, owner["user_id"]))
            self.assertEqual(db.rewards.find_one({"_id": reward})["stock"], 1)

        self.post(kid, "/switch", "/me/")
        self.unlock(kid, sibling["_id"], "4322")
        self.assertEqual(call(kid, kid_session, "POST", claim_url, {}, "test-api-stale-role").status_code, 409)
        self.assertEqual(self.get(kid, root_url + "/ledger").json["items"], [])
        native = self.app.test_client()
        csrf = self.get(native, root_url + "/session/bootstrap").json["csrf_token"]
        signed_in = native.post(root_url + "/session/login", base_url=HOST,
                                json={"identity": "family-api", "password": PASSWORD},
                                headers={"X-CSRF-Token": csrf})
        self.assertEqual(signed_in.status_code, 200)
        native_scope = self.get(native, root_url + "/session").json
        self.assertIsNone(native_scope["member"])
        native_headers = {"X-CSRF-Token": native_scope["csrf_token"]}
        unlocked = native.post(root_url + "/session/unlock", base_url=HOST,
                               json={"member_id": str(child["_id"]), "pin": "4321"}, headers=native_headers)
        self.assertEqual(unlocked.json["member_id"], str(child["_id"]))
        old_scope = self.get(native, root_url + "/session").json
        prior_cookie = native.get_cookie(self.app.config["SESSION_COOKIE_NAME"], domain="questly.test")
        old_device = self.app.test_client()
        old_device.set_cookie(prior_cookie.key, prior_cookie.value, domain="questly.test")
        renewed = native.post(root_url + "/session/renew", base_url=HOST,
                              json={"password": PASSWORD}, headers=native_headers)
        self.assertEqual(renewed.status_code, 200)
        self.assertNotEqual(renewed.json["scope"], old_scope["scope"])
        self.assertEqual(renewed.json["scope"], self.get(native, root_url + "/session").json["scope"])
        self.assertEqual(call(native, old_scope, "POST", claim_url, {}, "test-api-stale-login").status_code, 409)
        self.assertEqual(self.get(old_device, root_url + "/session").status_code, 401)
        self.assertEqual(self.get(native, root_url + "/session").json["member"]["id"], str(child["_id"]))
        self.assertEqual(native.post(root_url + "/session/lock", base_url=HOST, headers=native_headers).status_code, 204)
        self.assertIsNone(self.get(native, root_url + "/session").json["member"])
        self.assertEqual(native.post(root_url + "/session/logout", base_url=HOST, headers=native_headers).status_code, 204)
        self.assertEqual(self.get(native, root_url + "/session").status_code, 401)
        self.assertEqual(self.get(self.web, root_url + "/session").status_code, 200)

        for client in (self.web, kid):
            for name in ("self-hosting", "api-spec", "release.zip"):
                self.assertEqual(self.get(client, "/membership/data/" + name).status_code, 404)
        checked = self.app.test_cli_runner().invoke(args=["family-check", "--family-id", str(owner["family_id"])])
        self.assertEqual(checked.exit_code, 0, checked.output)
        report = json.loads(checked.output)
        self.assertEqual(report["pending_redemptions"], 0)
        self.assertEqual(report["ledger_discontinuities"], 0)
        self.assertEqual(report["child_balances_different_from_ledger"], 0)
        self.assertEqual(report["linked_pet_events_without_transaction"], 0)

        outsider = self.app.test_client()
        self.onboard(outsider, "family-api-outsider")
        other = self.create_family(outsider, "family-api-outsider", "接口另一家")
        self.unlock(outsider, other["user_id"], "904321")
        self.assertEqual(self.get(outsider, root_url + f"/ledger?kid_id={child['_id']}").status_code, 404)

    def test_approval_groups_and_original_debit_refund(self):
        from app.models import create_kid
        from app.services.redemptions import redeem

        self.onboard(self.web, "review-parent")
        owner = self.create_family(self.web, "review-parent", "验收家庭")
        fid = owner["family_id"]
        self.unlock(self.web, owner["user_id"], "904321")
        with self.app.app_context():
            db = family_db(fid)
            kid = create_kid(db, "小甲", None, None, pin="4321", points=40)
            sibling = create_kid(db, "小乙", None, None, pin="4322")
            for index, uid in enumerate((kid, kid, kid, sibling)):
                db.quest_claims.insert_one({
                    "kid_id": uid, "kid_name": "小甲" if uid == kid else "小乙",
                    "quest_title": f"待办{index}", "quest_emoji": "⭐", "quest_id": ObjectId(),
                    "created_at": now(), "period": "2026-12-14", "seq": 1, "points": 5, "status": "pending",
                })
            reward = {"title": "绘本", "emoji": "🎁", "active": True, "stock_mode": "fixed", "stock": 1, "cost": 8}
            db.rewards.insert_one(reward)
            order, error = redeem(db, db.users.find_one(kid), reward, idempotency_key="review-order")
            self.assertIsNone(error)
            db.rewards.update_one({"_id": reward["_id"]}, {"$set": {"cost": 90}})
            db.redemptions.update_one({"_id": order["_id"]}, {"$set": {"cost": 77}})

        path = f"/parent/approvals?kid={kid}"
        self.app.config["MODERN_UI_FAMILIES"] = set()
        classic = self.get(self.web, path).get_data(as_text=True)
        for label in ("任务待审核 · 4", "奖励待交付 · 1", "向小甲退还 8 积分"):
            self.assertIn(label, classic)
        self.app.config.update(MODERN_UI_FAMILIES={str(fid)}, PARTIAL_NAVIGATION="all", PARTIAL_FORMS=True)
        home = self.get(self.web, f"/parent/?kid={kid}").get_data(as_text=True)
        self.assertIn("奖励待交付 · 1", home)
        self.assertIn('name="quoted_refund" value="8"', home)

        def page(url):
            return self.web.get(url, base_url=HOST, headers={"X-Questly-Partial": "main-v1"}).json

        all_rows = page(path)["mainHtml"]
        self.assertIn(f'/parent/approvals?kid={kid}&amp;show=child', all_rows)
        path += "&show=child"
        data = page(path)
        html = data["mainHtml"]
        self.assertEqual(data["nav"]["approvals"], 5)
        self.assertNotIn("待办3", html)
        for label in ('任务待审核<b class="badge">3', '奖励待交付<b class="badge">1', '通过并发分',
                      '退回修改', '确认交付', '拒绝并退款', '将退还 <strong>8</strong>'):
            self.assertIn(label, html)
        self.assertNotIn("查看全家", html)
        self.assertIn('aria-controls="preview-child-options"', html)
        self.assertIn("<b>所有</b>", all_rows)
        self.assertEqual(all_rows.count('class="portrait portrait-all"'), 2)
        self.assertNotIn("仅看当前孩子", all_rows)
        self.assertIn("待办3", all_rows)
        self.assertIn('任务待审核<b class="badge">4', all_rows)
        csrf = re.search(r'name="_csrf" value="([^"]+)"', html)[1]

        def reject(quote):
            return self.web.post(f"/parent/approvals/redemption/{order['_id']}", base_url=HOST,
                                 data={"_csrf": csrf, "decision": "reject", "quoted_refund": quote, "next": path},
                                 headers={"X-Questly-Partial": "form-v1", "X-Questly-Scope": data["scope"]})

        for invalid in ("-8", "77"):
            self.assertEqual(reject(invalid).status_code, 422)
        with self.app.app_context():
            self.assertEqual(db.redemptions.find_one(order["_id"])["status"], "pending")
            self.assertEqual(db.users.find_one(kid)["points"], 32)
            self.assertEqual(db.rewards.find_one(reward["_id"])["stock"], 0)
        self.assertEqual(reject("8").status_code, 200)
        updated = page(path)
        self.assertEqual(updated["nav"]["approvals"], 4)
        for label in ("已向小甲退还 8 积分", "已退还 8 积分", "暂无待交付奖励"):
            self.assertIn(label, updated["mainHtml"])
        self.assertIn("已退还 8 积分", self.get(
            self.web, f"/parent/kid/{kid}?tab=history&records=redemptions").get_data(as_text=True))
        self.assertEqual(reject("8").status_code, 422)
        with self.app.app_context():
            self.assertEqual(db.users.find_one(kid)["points"], 40)
            self.assertEqual(db.rewards.find_one(reward["_id"])["stock"], 1)
            self.assertEqual(db.transactions.count_documents({"kind": "refund"}), 1)

    def test_family_exports_require_own_active_parent_binding_and_entitlement(self):
        from app.families import issue_invitation, join_family, leave_family
        from app.models import create_kid

        self.onboard(self.web, "export-owner")
        owner = self.create_family(self.web, "export-owner", "导出家庭")
        fid = owner["family_id"]
        self.unlock(self.web, owner["user_id"], "904321")
        peer = self.app.test_client()
        self.onboard(peer, "export-peer")
        with self.app.app_context():
            root = registry()
            account = root.accounts.find_one({"username": "export-peer"})["_id"]
            join_family(account, issue_invitation(fid, owner["account_id"]), "受邀家长", "4567")
            member = root.memberships.find_one({"account_id": account})
            root.families.update_one({"_id": fid}, {"$set": {"analysis_policy": "free"}})
            db = family_db(fid)
            managed = db.users.insert_one({"role": "parent", "managed_parent": True, "status": "active",
                                           "name": "托管家长", **pin_fields("3456")}).inserted_id
            child = create_kid(db, "小甲", None, None, pin="4321")
        self.unlock(peer, member["user_id"], "4567")
        self.app.config.update(FAMILY_API_V1=True, MODERN_UI_FAMILIES={str(fid)})
        paths = ["/membership/data/export/family.json", "/membership/data/export/children.csv"]

        def check_access(client, allowed):
            session = self.get(client, "/api/v1/session").json
            self.assertEqual("family_export" in session["capabilities"], allowed)
            headers = {"X-CSRF-Token": session["csrf_token"], "X-Questly-Scope": session["scope"]}
            for path, body in zip(paths, ({"format": "json"}, {"format": "csv", "table": "children"})):
                for source in ("web", "api"):
                    response = (self.get(client, path) if source == "web" else
                                client.post("/api/v1/parent/exports", json=body, headers=headers, base_url=HOST))
                    self.assertEqual(response.status_code, 200 if allowed else 403, (path, source))
                    content = response.get_data(as_text=True)
                    self.assertNotIn("pin_hash", content)
                    self.assertNotIn("export-owner", content)
                    self.assertEqual(str(child) in content, allowed)
            return headers

        check_access(self.web, True)
        peer_headers = check_access(peer, True)
        with self.app.app_context():
            for actor in (owner, member):
                for source in ("web", "api"):
                    self.assertEqual(db.audit_logs.count_documents({
                        "action": "family_data.exported", "account_id": actor["account_id"],
                        "membership_role": actor["role"], "family_id": fid, "source": source,
                        "status": "completed", "row_count": {"$gt": 0},
                    }), 2)
            root.families.update_one({"_id": fid}, {"$set": {"analysis_policy": "disabled"}})
        check_access(peer, False)
        with self.app.app_context():
            root.families.update_one({"_id": fid}, {"$set": {"analysis_policy": "free"}})
            leave_family(account, fid)
        for path in paths:
            self.assertIn(self.get(peer, path).status_code, (302, 403))
        self.assertIn(peer.post("/api/v1/parent/exports", json={"format": "json"}, headers=peer_headers,
                                base_url=HOST).status_code, (401, 403, 409))
        for uid, pin in ((managed, "3456"), (child, "4321")):
            self.post(self.web, "/switch", "/parent/")
            self.unlock(self.web, uid, pin)
            self.assertEqual(self.get(self.web, "/api/v1/session").json["member"]["id"], str(uid))
            check_access(self.web, False)
        with self.app.app_context():
            self.assertEqual(db.audit_logs.count_documents({"action": "family_data.exported"}), 8)

    def join_peer(self, owner, username):
        from app.families import issue_invitation, join_family

        peer = self.app.test_client()
        self.onboard(peer, username)
        with self.app.app_context():
            root = registry()
            account_id = root.accounts.find_one({"username": username})["_id"]
            code = issue_invitation(owner["family_id"], owner["account_id"])
            join_family(account_id, code, "受邀家长", "4567")
            member = root.memberships.find_one({"account_id": account_id})
        self.unlock(peer, member["user_id"], "4567")
        return peer, member

    def test_last_parent_only_can_restore_archive_and_must_unlock_again(self):
        from app.families import issue_invitation, leave_family
        from app.models import create_kid

        self.app.config["FAMILY_API_V1"] = True
        self.onboard(self.web, "former-owner")
        owner = self.create_family(self.web, "former-owner", "原家庭")
        peer, member = self.join_peer(owner, "last-parent")
        fid = owner["family_id"]
        with self.app.app_context():
            root, db = registry(), family_db(fid)
            kid_id = create_kid(db, "孩子", None, None, pin="4321", points=40)
            opening = db.transactions.find_one({"kid_id": kid_id})
            code = issue_invitation(fid, member["account_id"])
            leave_family(owner["account_id"], fid)
        self.assertEqual(self.post(peer, "/family/leave", "/parent/family", confirm="yes").location, "/who")
        html = self.get(peer, "/who").get_data(as_text=True)
        self.assertIn("原家庭", html)
        token = re.search(r'value="([a-f0-9]{24}:[0-9]+)"', html)[1]
        self.assertTrue(token.startswith(str(fid) + ":"))
        owner_page = self.get(self.web, "/who").get_data(as_text=True)
        for secret in ("原家庭", "restore-family", token):
            self.assertNotIn(secret, owner_page)
        form = dict(archive=token, password=PASSWORD, pin="4567", confirm="yes")

        def restore(client, **overrides):
            return self.post(client, "/who/restore", "/who", **{**form, **overrides})

        self.assertEqual(restore(self.web, pin="904321").location, "/who")
        self.assertEqual(restore(peer, confirm="").status_code, 403)
        self.assertEqual(restore(peer, password="wrong").location, "/who")
        self.assertEqual(restore(peer, pin="4321").location, "/who")
        self.assertEqual(root.families.find_one(fid)["status"], "archived")
        self.assertEqual(db.audit_logs.count_documents({"action": "family.restored"}), 0)
        self.assertEqual(restore(peer).location, "/who")
        self.assertIsNone(self.get(peer, "/api/v1/session").json["member"])
        self.assertEqual(self.get(peer, "/api/v1/dashboard").status_code, 403)
        self.assertNotIn("restore-family", self.get(peer, "/who").get_data(as_text=True))
        self.assertEqual(restore(peer).status_code, 409)
        self.assertEqual(self.unlock(peer, member["user_id"], "4567").location, "/parent/")
        restored = root.memberships.find_one(member["_id"])
        self.assertEqual((restored["status"], restored["role"]), ("active", "parent"))
        self.assertNotIn("left_at", restored)
        self.assertEqual(root.memberships.find_one(owner["_id"])["status"], "left")
        self.assertEqual(db.users.find_one(owner["user_id"])["status"], "inactive")
        self.assertEqual(db.users.find_one(kid_id)["points"], 40)
        self.assertEqual(db.transactions.find_one(opening["_id"]), opening)
        self.assertEqual(root.family_invitations.find_one(token_key(code))["status"], "revoked")
        self.post(peer, "/family/leave", "/parent/family", confirm="yes")
        self.assertEqual(restore(peer).location, "/who")
        self.assertEqual(root.families.find_one(fid)["status"], "archived")
        self.assertEqual(db.audit_logs.count_documents({"action": "family.restored"}), 1)

    def test_archive_selection_requires_its_own_pin_and_a_live_password_session(self):
        from app.families import create_family, leave_family, restore_family, RestoreDenied

        self.onboard(self.web, "multi-archive")
        member = self.create_family(self.web, "multi-archive", "较早的家庭")
        aid, fid = member["account_id"], member["family_id"]
        with self.app.app_context():
            root = registry()
            leave_family(aid, fid)
            second = create_family(aid, "最近的家庭", "Asia/Shanghai", "家长", "5555")
            leave_family(aid, second)
            revision = root.families.find_one(fid)["members_revision"]
            session = root.account_sessions.find_one({"account_id": aid})
            root.account_sessions.delete_one({"_id": session["_id"]})
            with self.assertRaises(RestoreDenied):
                restore_family(session, fid, revision, PASSWORD, "904321")
        self.post(self.web, "/login", "/login", identity="multi-archive", password=PASSWORD)
        html = self.get(self.web, "/who").get_data(as_text=True)
        self.assertEqual(html.count('name="archive"'), 2)
        self.assertLess(html.index("最近的家庭"), html.index("较早的家庭"))
        self.assertNotRegex(html, r'name="archive"[^>]+checked')
        archive = f"{fid}:{revision}"
        data = {"confirm": "yes", "archive": archive, "password": PASSWORD, "pin": "904321"}
        self.assertEqual(self.web.post("/who/restore", base_url=HOST, data=data).status_code, 400)
        self.assertEqual(self.post(self.web, "/who/restore", "/who", **dict(data, archive="")).status_code, 400)
        self.post(self.web, "/who/restore", "/who", **dict(data, pin="5555"))
        self.assertEqual(root.families.count_documents({"status": "archived"}), 2)
        self.post(self.web, "/who/restore", "/who", **data)
        self.assertEqual(root.families.find_one(fid)["status"], "active")
        self.assertEqual(root.families.find_one(second)["status"], "archived")
        self.assertEqual(self.post(self.web, "/who/restore", "/who", **data).status_code, 409)
        with self.app.app_context():
            leave_family(aid, fid)
            root.accounts.update_one({"_id": aid}, {"$unset": {"password_hash": ""}})
        html = self.get(self.web, "/who").get_data(as_text=True)
        self.assertIn("暂时无法自助恢复", html)
        self.assertNotIn('action="/who/restore"', html)
        data["archive"] = f"{fid}:{root.families.find_one(fid)['members_revision']}"
        self.post(self.web, "/who/restore", "/who", **data)
        self.assertEqual(root.families.count_documents({"status": "archived"}), 2)

    def test_archive_recovery_rejects_locked_families_and_limits_attempts(self):
        from app.families import leave_family

        self.onboard(self.web, "archive-owner")
        owner = self.create_family(self.web, "archive-owner", "已归档")
        fid = owner["family_id"]
        with self.app.app_context():
            leave_family(owner["account_id"], fid)
            root = registry()
            token = f"{fid}:{root.families.find_one(fid)['members_revision']}"
        form = dict(archive=token, password=PASSWORD, pin="904321", confirm="yes")
        root.families.update_one({"_id": fid}, {"$set": {"status": "frozen"}})
        self.assertNotIn("restore-family", self.get(self.web, "/who").get_data(as_text=True))
        self.post(self.web, "/who/restore", "/who", **form)
        self.assertEqual(root.families.find_one(fid)["status"], "frozen")
        root.families.update_one({"_id": fid}, {"$set": {"status": "archived"},
                                               "$unset": {"archived_by_account_id": ""}})
        self.assertNotIn("restore-family", self.get(self.web, "/who").get_data(as_text=True))
        for _ in range(4):
            self.assertEqual(self.post(self.web, "/who/restore", "/who", **form).status_code, 302)
        self.assertEqual(self.post(self.web, "/who/restore", "/who", **form).status_code, 429)
        self.assertEqual(root.families.find_one(fid)["status"], "archived")

    def test_archive_recovery_and_creation_are_mutually_exclusive_across_devices(self):
        from threading import Barrier
        from app.families import leave_family

        self.onboard(self.web, "race-recovery")
        owner = self.create_family(self.web, "race-recovery", "原家庭")
        device = self.app.test_client()
        self.post(device, "/login", "/login", identity="race-recovery", password=PASSWORD)
        fid = owner["family_id"]
        with self.app.app_context():
            leave_family(owner["account_id"], fid)
            root = registry()
            token = f"{fid}:{root.families.find_one(fid)['members_revision']}"
        start = Barrier(2, timeout=10)

        def submit(client, path, fields):
            page = self.get(client, "/who").get_data(as_text=True)
            fields["_csrf"] = re.search(r'name="_csrf" value="([^"]+)"', page)[1]
            start.wait()
            return client.post(path, data=fields, base_url=HOST).status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            restore = pool.submit(submit, self.web, "/who/restore",
                                  dict(archive=token, password=PASSWORD, pin="904321", confirm="yes"))
            create = pool.submit(submit, device, "/who/family",
                                 dict(name="新家庭", display_name="家长", pin="1234", timezone="Asia/Shanghai"))
            self.assertIn(restore.result(), (302, 409))
            self.assertIn(create.result(), (302, 409))
        self.assertEqual(root.memberships.count_documents({"account_id": owner["account_id"], "status": "active"}), 1)
        self.assertEqual(root.families.count_documents({"status": "active"}), 1)
        self.assertNotIn("restore-family", self.get(device, "/who").get_data(as_text=True))

    def test_family_api_off_hides_all_routes_including_writes(self):
        routes = [r for r in self.app.url_map.iter_rules() if r.endpoint.startswith("api_v1.")]
        self.assertEqual(len(routes), 42)
        self.app.config["FAMILY_API_V1"] = False
        for rule in routes:
            path = re.sub(r"<[^>]+>", str(ObjectId()), rule.rule)
            method, = rule.methods - {"OPTIONS", "HEAD"}
            resp = self.web.open(path, base_url=HOST, method=method)
            self.assertEqual(resp.status_code, 404, path)
            self.assertTrue(resp.cache_control.no_store, path)
        self.assertEqual(self.get(self.web, "/login").status_code, 200)

    def test_family_api_competing_parents_and_foreign_scope(self):
        from threading import Barrier
        from app.models import claim_quest, create_kid, redeem

        self.app.config["FAMILY_API_V1"] = True
        self.onboard(self.web, "api-owner")
        owner = self.create_family(self.web, "api-owner", "接口并发")
        self.unlock(self.web, owner["user_id"], "904321")
        peer, _ = self.join_peer(owner, "api-parent")
        outside = self.app.test_client()
        self.onboard(outside, "api-foreign")
        other = self.create_family(outside, "api-foreign", "其他家庭")
        self.unlock(outside, other["user_id"], "904321")
        with self.app.app_context():
            db = family_db(owner["family_id"])
            kid_id = create_kid(db, "孩子", None, None, pin="4321", points=40)
            kid = db.users.find_one(kid_id)
            quest = {"title": "测试", "active": True, "points": 10, "repeat": "daily", "subtasks": []}
            db.quests.insert_one(quest)
            claim, error = claim_quest(db, quest, kid, now(), "test-race-claim")
            self.assertIsNone(error)
            reward = {"title": "画笔", "active": True, "stock_mode": "fixed", "stock": 1, "cost": 8}
            db.rewards.insert_one(reward)
            order, error = redeem(db, kid, reward, idempotency_key="test-race-redeem")
            self.assertIsNone(error)
        headers = {}
        for client in (self.web, peer, outside):
            ctx = self.get(client, "/api/v1/session").json
            headers[client] = {"X-CSRF-Token": ctx["csrf_token"], "X-Questly-Scope": ctx["scope"]}
        self.assertEqual(self.get(outside, f"/api/v1/ledger?kid_id={kid_id}").status_code, 404)
        for category, item, body in (("claims", claim, {"decision": "approve"}),
                                     ("redemptions", order, {"decision": "reject", "quoted_refund": 8})):
            path = f"/api/v1/parent/{category}/{item['_id']}/decision"
            self.assertEqual(outside.post(path, json=body, headers=headers[outside], base_url=HOST).status_code, 404)
            start = Barrier(2, timeout=10)

            def decide(client):
                start.wait()
                return client.post(path, json=body, headers=headers[client], base_url=HOST).status_code

            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(decide, (self.web, peer)))
            self.assertEqual(sorted(results), [200, 409])
            winner = (self.web, peer)[results.index(200)]
            self.assertEqual(winner.post(path, json=body, headers=headers[winner], base_url=HOST).status_code, 200)
        self.assertEqual(db.users.find_one(kid_id)["points"], 50)
        self.assertEqual(db.rewards.find_one(reward["_id"])["stock"], 1)
        self.assertCountEqual(db.transactions.distinct("kind"), ["opening_balance", "quest", "redeem", "refund"])
        self.assertEqual(db.transactions.count_documents({"kid_id": kid_id}), 4)

    def test_harmony_skips_website_oauth_and_blocks_checkout_even_with_web_providers(self):
        embedded = {"User-Agent": "Mozilla/5.0 QuestlyHarmony QuestlyHuaweiEmbed"}

        def app_page(path):
            return self.web.get(path, headers=embedded, base_url=HOST).get_data(as_text=True)

        def app_post(path, page, **data):
            data["_csrf"] = re.search(r'name="_csrf" value="([^"]+)"', app_page(page))[1]
            return self.web.post(path, data=data, headers=embedded, base_url=HOST)

        self.assertNotIn("/auth/wechat/web", self.get(self.web, "/login").get_data(as_text=True))
        channel = Mock()
        channel.enabled.return_value = True
        self.app.config.update(WECHAT_WEB_ID="test-site", WECHAT_WEB_SECRET="test-only",
                               WECHAT_PLATFORM_NAMESPACE="test-namespace", PAYMENT_GATEWAY=channel)
        self.assertIn("/auth/wechat/web", self.get(self.web, "/login").get_data(as_text=True))
        self.assertIn("questly-huawei-login", app_page("/login"))
        self.assertNotIn("/auth/wechat/web", app_page("/login"))
        with patch("app.views.identities.https_json") as request_token:
            self.assertEqual(app_post("/auth/wechat/web", "/login").status_code, 404)
            callback = self.web.get("/auth/wechat/callback?state=test&code=test", headers=embedded, base_url=HOST)
            self.assertEqual(callback.status_code, 404)
            request_token.assert_not_called()
        self.onboard(self.web, "harmony-parent")
        owner = self.create_family(self.web, "harmony-parent", "鸿蒙家庭")
        self.unlock(self.web, owner["user_id"], "904321")
        self.assertNotIn("/auth/wechat/web", app_page("/parent/account"))
        self.assertEqual(app_post("/auth/wechat/web", "/parent/account").status_code, 404)
        with self.app.app_context():
            root = registry()
            price = root.membership_prices.insert_one({"plan": "month", "name": "月度会员", "days": 30,
                                                        "amount": 600, "online": True, "active": True,
                                                        "effective_at": now()}).inserted_id
            order_id = "a" * 32
            root.payment_orders.insert_one({"_id": order_id, "family_id": owner["family_id"],
                                            "account_id": owner["account_id"], "status": "pending",
                                            "name": "测试订单", "days": 30, "amount": 600, "created_at": now()})
        path = "/membership/orders/" + order_id
        self.assertIn("微信支付购买", self.get(self.web, "/membership").get_data(as_text=True))
        self.assertIn("显示微信付款码", self.get(self.web, path).get_data(as_text=True))
        page = app_page("/membership")
        self.assertIn("鸿蒙端暂未开放会员购买", page)
        self.assertIn("测试订单", page)
        self.assertNotIn("微信支付购买", page)
        detail = app_page(path)
        self.assertIn("刷新订单状态", detail)
        self.assertIn("鸿蒙端暂未开放支付", detail)
        self.assertNotIn("显示微信付款码", detail)
        self.assertEqual(app_post("/membership/orders", "/membership", price_id=str(price),
                                  idempotency_key="b" * 32).status_code, 403)
        self.assertEqual(app_post(path + "/qr", path).status_code, 403)
        self.assertEqual(root.payment_orders.count_documents({}), 1)
        channel.create_order.assert_not_called()

    def test_ops_development_requires_an_admin_grant_for_page_and_downloads(self):
        page = "/ops?section=development"
        spec, release = "/ops/development/api-spec", "/ops/development/release.zip"
        self.app.config.update(OPS_PASSWORD_HASH=generate_password_hash("test-only"), OPS_TOTP_SECRET="test-only")
        for step, role in enumerate(("support", "billing", "admin"), 1):
            self.app.config["OPS_ROLE"] = role
            client = self.app.test_client()
            for path in (page, spec, release):
                self.assertEqual(self.get(client, path).location, "/ops/login")
            with patch("app.views.ops._totp_step", return_value=step):
                response = self.post(client, "/ops/login", "/ops/login", password="test-only", code="123456")
            self.assertEqual(response.location, "/ops")
            menu = self.get(client, "/ops").get_data(as_text=True)
            if role != "admin":
                self.assertNotIn("开发与自托管", menu)
                for path in (page, spec, release):
                    self.assertEqual(self.get(client, path).status_code, 403)
                continue
            self.assertIn("开发与自托管", menu)
            html = self.get(client, page).get_data(as_text=True)
            self.assertIn(spec, html)
            self.assertIn(release, html)
            with self.get(client, spec) as docs:
                self.assertIn("家庭 API v1", docs.get_data(as_text=True))
                self.assertTrue(docs.cache_control.no_store)
            package = self.get(client, release)
            self.assertTrue(package.cache_control.no_store)
            self.assertIn(f"questly-web-{__version__}.zip", package.headers["Content-Disposition"])
            with ZipFile(io.BytesIO(package.data)) as archive:
                self.assertIsNone(archive.testzip())
                self.assertIn("docker-compose.yml", archive.namelist())
                self.assertIn(f"Questly Web {VERSION_LABEL}", archive.read("README.md").decode())
                self.assertIn("app/views/api_v1/__init__.py", archive.namelist())
                self.assertIn("docs/archive/web-release-notes-before-beta.md", archive.namelist())
                self.assertIn("docs/api/v1/openapi.json", archive.namelist())
                self.assertIn("scripts/mock_api_v1.py", archive.namelist())
                self.assertIn(b"FAMILY_API_V1=off", archive.read(".env.example"))
                self.assertNotIn(".env", archive.namelist())
                self.assertFalse(any("backup" in name or "mongo-data" in name for name in archive.namelist()))
                self.assertIn("app/templates/billing/self_hosting_readme.md", archive.namelist())
                self.assertTrue(any(name.endswith(".webp") for name in archive.namelist()))

    def test_data_view_and_exports_share_the_family_boundary_and_selected_tables(self):
        self.onboard(self.web, "family-data")
        owner = self.create_family(self.web, "family-data", "验收家庭")
        self.unlock(self.web, owner["user_id"], "904321")
        link = "/membership/data"
        csv_path = link + "/export/ledger.csv"
        json_path = link + "/export/family.json"
        self.assertEqual(self.get(self.web, link).status_code, 403)
        self.assertEqual(self.get(self.web, csv_path).status_code, 403)
        self.assertEqual(self.get(self.web, json_path).status_code, 403)
        self.post(self.web, "/parent/family/kids", "/parent/family", name="测试孩子", pin="4321")

        outsider = self.app.test_client()
        self.onboard(outsider, "outsider-data")
        other = self.create_family(outsider, "outsider-data", "其他家庭")
        with self.app.app_context():
            family_id = owner["family_id"]
            registry().families.update_one({"_id": family_id}, {"$set": {"analysis_policy": "free"}})
            family_db(other["family_id"]).transactions.insert_one({"reason": "另一家庭的记录"})
            db = family_db(family_id)
            kid = db.users.find_one({"role": "kid"})
            task = db.quests.insert_one({"title": "测试任务", "points": 10, "assigned_to": [kid["_id"]]}).inserted_id
            gift = db.rewards.insert_one({"title": "测试奖励", "cost": 3}).inserted_id
            db.quest_claims.insert_one({"quest_id": task, "quest_title": "任务申请", "kid_id": kid["_id"], "status": "pending"})
            db.redemptions.insert_one({"reward_id": gift, "reward_title": "兑换申请", "kid_id": kid["_id"], "status": "rejected"})
            db.transactions.insert_one({"kid_id": kid["_id"], "reason": " =1+1", "kind": "redeem", "delta": -3,
                                        "balance_after": 10, "created_at": now()})
        self.app.config.update(MODERN_UI_FAMILIES={str(family_id)}, PARTIAL_NAVIGATION="all")

        for table, value in (("children", "测试孩子"), ("tasks", "测试任务"), ("rewards", "测试奖励"),
                             ("applications", "兑换申请"), ("ledger", " =1+1")):
            page = self.web.get(f"{link}?table={table}", base_url=HOST, headers={"X-Questly-Partial": "main-v1"})
            self.assertEqual(page.status_code, 200)
            self.assertIn(value, page.json["mainHtml"])
            toolbar = page.json["mainHtml"].split('class="data-toolbar"', 1)[1].split("</div>", 1)[0]
            self.assertLess(toolbar.index('class="data-table-filter"'), toolbar.index('class="data-columns"'))
            self.assertLess(toolbar.index('class="data-columns"'), toolbar.index("导出当前表"))
            self.assertNotIn("开发与自托管", page.json["mainHtml"])
            self.assertNotIn("release.zip", page.json["mainHtml"])
            expected = {"children": [1, 3, 4, 5, 6], "tasks": [1, 3, 4, 6], "rewards": [1, 3, 4],
                        "applications": [10, 2, 3, 5, 7, 8, 9], "ledger": [10, 2, 3, 4, 5, 6, 7, 8]}[table]
            checked = re.findall(r'name="column" value="(\d+)" checked', toolbar)
            self.assertEqual(list(map(int, checked)), expected)
            thead = page.json["mainHtml"].split("<thead>")[1].split("</thead>")[0]
            self.assertNotRegex(thead, "编号|头像|图标")
            href = re.search(r'href="([^"]+\.csv[^"]*)"', toolbar).group(1).replace("&amp;", "&")
            self.assertEqual(parse_qs(urlsplit(href).query)["column"], checked)
            if table in ("applications", "ledger"):
                self.assertIn('scope="col">孩子姓名', thead)
                self.assertIn("测试孩子", page.json["mainHtml"])
                exported = list(csv.DictReader(io.StringIO(self.get(self.web, href).data.decode("utf-8-sig"))))
                self.assertTrue(exported)
                self.assertTrue(all(row["孩子姓名"] == "测试孩子" for row in exported))
                custom = self.get(self.web, f"{link}?table={table}&column=2").get_data(as_text=True)
                self.assertNotIn("测试孩子", custom.split("<tbody>")[1].split("</tbody>")[0])
        all_columns = "&".join(f"column={i}" for i in range(7))
        custom = self.get(self.web, link + "?table=children&" + all_columns).get_data(as_text=True)
        self.assertIn('scope="col">编号', custom)
        self.assertIn('scope="col">头像', custom)
        self.assertIn("children.csv?" + all_columns, custom.replace("&amp;", "&"))
        selected = self.get(self.web, csv_path + "?column=0&column=2")
        self.assertEqual(selected.data.decode("utf-8-sig").splitlines()[0], "编号,名称")
        self.assertEqual(self.get(self.web, link + "?table=users").status_code, 404)

        export = self.get(self.web, csv_path)
        self.assertIn("积分流水.csv", unquote(export.headers["Content-Disposition"]))
        self.assertEqual(export.headers["Cache-Control"], "no-store")
        rows = list(csv.DictReader(io.StringIO(export.data.decode("utf-8-sig"))))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["名称"], "' =1+1")
        self.assertEqual(rows[0]["积分变动"], "-3")
        self.assertIn("关联编号", rows[0])

        export = self.get(self.web, json_path)
        self.assertIn("家庭积分.json", unquote(export.headers["Content-Disposition"]))
        body = export.json
        self.assertEqual(body["家庭"], "验收家庭")
        self.assertEqual(set(body), {"家庭", "每积分生命值", "数据版本", "孩子", "任务", "奖励", "申请", "积分流水"})
        self.assertEqual({row["类别"] for row in body["申请"]}, {"任务", "兑换"})
        self.assertEqual(body["积分流水"][0]["名称"], " =1+1")
        self.assertEqual(len(body["积分流水"]), 1)
        self.assertNotIn("pin_hash", body["孩子"][0])
        self.assertNotIn("孩子姓名", body["申请"][0])
        with self.app.app_context():
            old_id = db.users.insert_one({"role": "kid", "status": "inactive", "name": "测试孩子"}).inserted_id
            db.transactions.insert_one({"kid_id": old_id, "reason": "旧流水", "delta": 1, "created_at": now()})
        old = self.get(self.web, csv_path + "?column=10&column=2")
        self.assertIn("测试孩子（已停用）,旧流水", old.data.decode("utf-8-sig"))

        self.unlock(self.web, kid["_id"], "4321")
        self.assertEqual(self.get(self.web, csv_path).status_code, 403)
        self.assertEqual(self.get(self.web, json_path).status_code, 403)

    def test_history_filters_before_pagination_and_links_only_current_child_records(self):
        self.app.config.update(PARTIAL_NAVIGATION="all", KID_PARTIAL_NAVIGATION="all")
        self.onboard(self.web, "history-owner")
        family = self.create_family(self.web, "history-owner", "历史试点")
        self.app.config["MODERN_UI_FAMILIES"] = {str(family["family_id"])}
        self.unlock(self.web, family["user_id"], "904321")
        self.post(self.web, "/parent/family/kids", "/parent/family", name="历史孩子", pin="4321")
        self.post(self.web, "/parent/family/kids", "/parent/family", name="另一位孩子", pin="7832")
        start = datetime(2026, 12, 12, 16, tzinfo=timezone.utc)
        with self.app.app_context():
            db = family_db(family["family_id"])
            child = db.users.find_one({"name": "历史孩子"})["_id"]
            other = db.users.find_one({"name": "另一位孩子"})["_id"]
            claim = ObjectId()
            transaction = db.transactions.insert_one({
                "kid_id": child, "reason": "关联积分入账",
                "kind": "quest", "delta": 10, "balance_after": 20, "created_at": start,
                "pet_effect": {"applied": True, "hp_after": 100, "applied_hp_delta": 5},
            }).inserted_id
            db.quest_claims.insert_many([
                {"_id": claim if i == 0 else ObjectId(), "kid_id": child, "kid_name": "历史孩子",
                 "quest_id": ObjectId(), "quest_title": f"当日任务-{i:02}", "points": 10,
                 "status": "approved", "created_at": start + timedelta(seconds=i),
                 **({"transaction_id": transaction} if i == 0 else {})}
                for i in range(31)
            ])
            for name, stamp, kid_id in (
                ("昨日任务", start - timedelta(seconds=1), child),
                ("次日任务", start + timedelta(days=1), child),
                ("别人的任务", start, other),
            ):
                db.quest_claims.insert_one({
                    "kid_id": kid_id, "kid_name": "孩子", "quest_id": ObjectId(), "quest_title": name,
                    "points": 10, "status": "approved", "created_at": stamp,
                })
            db.redemptions.insert_one({"kid_id": child, "reward_title": "专属奖励单", "cost": 3,
                                       "status": "approved", "created_at": start})
            db.pet_events.insert_many([
                {"kid_id": kid_id, "transaction_id": txn, "event_type": "points_linked",
                 "reason": title, "hp_before": 95, "hp_after": 100, "applied_hp_delta": 5,
                 "created_at": start}
                for kid_id, txn, title in [(child, transaction, "我的生命值联动"), (other, ObjectId(), "别人的生命值")]
            ])
        path = f"/parent/kid/{child}?tab=history"
        date_filter = "&start=2026-12-13&end=2026-12-13"
        headers = {"X-Questly-Partial": "main-v1"}

        def html(url):
            response = self.web.get(url, base_url=HOST, headers=headers)
            self.assertEqual(response.status_code, 200)
            return response.json["mainHtml"]

        def assert_toolbar(page):
            toolbar = page.split('<form class="history-filter"', 1)[1].split('</form>', 1)[0]
            self.assertEqual(page.count('class="history-types"'), 1)
            self.assertEqual(page.count('class="history-search"'), 1)
            self.assertLess(toolbar.index('class="history-types"'), toolbar.index('id="history-filter"'))
            self.assertLess(toolbar.index('id="history-filter"'), toolbar.index('<details class="history-dates">'))
            self.assertLess(toolbar.index('<details class="history-dates">'), toolbar.index('class="history-search"'))

        all_records = path + "&show=all"
        events = html(path + "&records=pets")
        self.assertIn("<b>所有</b>", events)
        self.assertIn(f"/parent/kid/{child}?show=child&amp;tab=history", events)
        path += "&show=child"
        self.assertNotIn("别人的生命值", html(path + "&records=pets"))
        self.assertIn("别人的生命值", events)
        self.assertIn("我的生命值联动", events)
        self.assertIn("另一位孩子 · ", events)
        self.assertIn('name="show" value="all"', events)
        self.assertIn("专属奖励单", html(all_records + "&records=redemptions"))
        combined = html(all_records + "&records=applications&filter=approved" + date_filter)
        link = re.search(r'href="([^"]*before=[^"]+)"', combined)[1].replace("&amp;", "&")
        self.assertIn("show=all", link)
        self.assertIn("别人的任务", html(link))
        self.assertIn("当日任务-00", html(link))
        self.assertNotIn("昨日任务", html(link))
        first = html(path + "&records=applications&filter=approved" + date_filter)
        self.assertIn("当日任务-30", first)
        assert_toolbar(first)
        assert_toolbar(combined)
        self.assertIn('name="show" value="child"', first)
        self.assertIn("show=child", re.search(r'href="([^"]*before=[^"]+)"', first)[1])
        self.assertIn('<details class="history-dates">', first)
        self.assertIn('<span class="date-value">2026-12-13</span>', first)
        self.assertIn('data-clear-dates', first)
        self.assertNotIn('data-preview-submit', first.split('class="history-dates"', 1)[1].split("</details>", 1)[0])
        for hidden in ("当日任务-00", "昨日任务", "次日任务", "别人的任务", "专属奖励单"):
            self.assertNotIn(hidden, first)
        cursor = re.search(r"before=([a-f0-9]{24})", first)[1]
        last = html(path + "&records=applications&filter=approved" + date_filter + f"&before={cursor}")
        self.assertIn("当日任务-00", last)
        self.assertIn(f"ref={claim}", last)
        self.assertNotIn("当日任务-01", last)
        self.assertIn("专属奖励单", html(path + "&records=redemptions"))
        ledger = html(path + f"&ref={claim}" + date_filter)
        self.assertIn("关联积分入账", ledger)
        self.assertIn(f"ref={transaction}", ledger)
        self.assertIn("开始日期不能晚于结束日期", html(path + "&start=2026-12-14&end=2026-12-13"))

        self.post(self.web, "/switch", "/parent/family")
        self.unlock(self.web, child, "4321")
        child_page = html(f"/me/stuff?tab=history&records=pets&kid_id={other}&ref={transaction}")
        self.assertIn("我的生命值联动", child_page)
        assert_toolbar(child_page)
        self.assertNotIn('class="date-value"', child_page)
        self.assertIn("95 → 100", child_page)
        self.assertNotIn("别人的生命值", child_page)
        self.assertNotIn('id="preview-child-options"', child_page)
        own = html("/me/stuff?tab=history&records=pets&show=all")
        self.assertNotIn("别人的生命值", own)
        self.assertIn("我的生命值联动", own)


    def test_default_layout_for_new_and_existing_family_and_rollback(self):
        self.app.config.update(PARTIAL_NAVIGATION="all", KID_PARTIAL_NAVIGATION="all")
        self.onboard(self.web, "default-family")
        owner = self.create_family(self.web, "default-family", "新家庭")
        self.unlock(self.web, owner["user_id"], "904321")
        self.assertIn("添加第一个孩子", self.get(self.web, "/parent/").get_data(as_text=True))
        self.post(self.web, "/parent/family/kids", "/parent/family", name="小甲", pin="4321")
        with self.app.app_context():
            kid = family_db(owner["family_id"]).users.find_one({"role": "kid"})
        child = self.app.test_client()
        self.post(child, "/login", "/login", identity="default-family", password=PASSWORD)
        self.unlock(child, kid["_id"], "4321")
        default = self.app.config["MODERN_UI_FAMILIES"]
        for client, path in ((self.web, "/parent/"), (child, "/me/")):
            for agent in ("Browser", "QuestlyHarmony"):
                scopes = []
                for selection, modern in ((default, True), (set(), False), (default, True)):
                    self.app.config["MODERN_UI_FAMILIES"] = selection
                    headers = {"User-Agent": agent}
                    page = client.get(path, base_url=HOST, headers=headers)
                    self.assertEqual(page.status_code, 200)
                    self.assertEqual(b'family-layout.css' in page.data, modern)
                    fragment = client.get(path, base_url=HOST, headers={**headers, "X-Questly-Partial": "main-v1"})
                    scopes.append(fragment.json["scope"])
                self.assertNotEqual(scopes[0], scopes[1])
                self.assertEqual(scopes[0], scopes[2])

    def test_modern_layout_keeps_parent_navigation_and_respects_the_family_allowlist(self):
        self.app.config["PARTIAL_NAVIGATION"] = "all"
        self.onboard(self.web, "modern-family")
        family = self.create_family(self.web, "modern-family", "试点家庭")
        self.unlock(self.web, family["user_id"], "904321")
        self.post(self.web, "/parent/family/kids", "/parent/family", name="小甲", pin="4321")
        self.assertIn("modern-parent", self.get(self.web, "/parent/").get_data(as_text=True))

        self.app.config["MODERN_UI_FAMILIES"] = {str(family["family_id"])}
        for agent in ("Browser", "QuestlyHarmony"):
            full = self.web.get("/parent/", base_url=HOST, headers={"User-Agent": agent})
            html = full.get_data(as_text=True)
            self.assertIn("modern-parent", html)
            self.assertIn('class="preview-ui"', html)
            self.assertEqual("maximum-scale=1, user-scalable=no" in html, agent == "QuestlyHarmony")
            self.assertIn("style.css?v=39", html)
            self.assertIn("family-layout.css?v=65", html)
            self.assertIn("partial-navigation.js?v=16", html)
            self.assertIn("family-preview.js?v=23", html)
            dock = html.split('<nav class="bottom preview-bottom"', 1)[1].split("</nav>", 1)[0]
            self.assertEqual(dock.count('class="dock-outline"'), 5)
            self.assertEqual(dock.count('class="dock-solid"'), 5)
            self.assertEqual(dock.count('aria-current="page"'), 1)
            self.assertIn('class="hero"', html)
            self.assertIn("icons/icon.svg", html)
            self.assertIn('data-preview-key="wallet"', html)
            sidebar = html.split('id="preview-sidebar"', 1)[1].split("</aside>", 1)[0]
            self.assertIn("审核申请", sidebar)
            self.assertNotIn("待审核申请", sidebar)
            self.assertNotIn("家庭与孩子", sidebar)
            self.assertEqual(sidebar.count('data-preview-key="family"'), 1)
            self.assertIn('data-preview-key="family"', sidebar.split('class="foot"', 1)[1])
            self.assertIn('class="pick logout"', html)
            scope = re.search(r'data-partial-scope="([^"]+)"', html)[1]
            page = self.web.get("/parent/quests", base_url=HOST, headers={
                "User-Agent": agent, "X-Questly-Partial": "main-v1",
            })
            self.assertEqual(page.json["scope"], scope)
            self.assertEqual(page.json["nav"]["page"], "parent.quests")
            self.assertEqual(page.json["nav"]["previewKey"], "tasks")
            self.assertNotIn('id="preview-sidebar"', page.json["mainHtml"])
            for path, endpoint, key, control in (
                ("/parent/family", "parent.family", "family", 'data-preview-dialog="preview-kid-add"'),
                ("/parent/settings", "parent.settings", "settings", 'data-open-sheet="release-sheet"'),
            ):
                self.assertIn(f'data-partial-link="{endpoint}"', html)
                response = self.web.get(path, base_url=HOST, headers={
                    "User-Agent": agent, "X-Questly-Partial": "main-v1",
                })
                payload = response.json
                self.assertEqual(payload["scope"], scope)
                self.assertEqual(payload["nav"]["page"], endpoint)
                self.assertEqual(payload["nav"]["previewKey"], key)
                self.assertIn(control, payload["mainHtml"])
                if key == "settings":
                    settings = payload["mainHtml"]
                    self.assertNotIn("退出当前设备", settings)
                    self.assertIn('aria-labelledby="settings-about-title"', settings)
                    self.assertIn('data-open-sheet="about-sheet"', settings)
                    self.assertEqual(settings.count("data-close-sheet"), 2)
                    self.assertIn("icons/icon.svg", settings)
                self.assertNotIn('id="preview-sidebar"', payload["mainHtml"])
                self.assertNotIn("data-partial-form", payload["mainHtml"])
        self.app.config["MODERN_UI_FAMILIES"] = {str(ObjectId())}
        self.assertNotIn("modern-parent", self.get(self.web, "/parent/").get_data(as_text=True))

    def test_site_appearance_and_child_shop(self):
        from app.models import create_kid
        self.onboard(self.web, "appearance-owner")
        owner = self.create_family(self.web, "appearance-owner", "测试家庭")
        self.unlock(self.web, owner["user_id"], "904321")
        with self.app.app_context():
            db = family_db(owner["family_id"])
            kid_id = create_kid(db, "小甲", None, None, pin="4321", points=8)
            db.rewards.insert_many([{"active": True, "title": "礼物", "cost": cost, "emoji": "🎁",
                                     "stock_mode": "unlimited"} for cost in (4, 12)])
        self.post(self.web, "/parent/theme", "/parent/theme", theme="ocean")
        self.post(self.web, "/parent/theme", "/parent/theme", theme="invalid")
        for path in ("/parent/", "/privacy", "/membership", "/parent/pet-rules"):
            self.assertIn('data-theme="ocean"', self.get(self.web, path).get_data(as_text=True))
        child = self.app.test_client()
        self.post(child, "/login", "/login", identity="appearance-owner", password=PASSWORD)
        self.unlock(child, kid_id, "4321")
        self.post(child, "/me/theme", "/me/theme", theme="grape")
        page = self.get(child, "/me/shop").get_data(as_text=True)
        self.assertIn('data-theme="grape"', page)
        self.assertIn('href="/me/theme"', page.split('id="preview-role"', 1)[1])
        self.assertNotIn('href="/me/theme"', page.split('</aside>', 1)[0])
        self.assertNotIn('class="foot"', page)
        self.assertIn('class="preview-dialog reward-checkout"', page)
        self.assertIn('name="quoted_cost"', page)
        self.assertIn('/me/goal/', page)
        self.assertNotIn('name="member_scope"', page)
        self.assertNotIn('pet-card__face', self.get(child, "/me/pet").get_data(as_text=True))
        with self.app.app_context():
            db = family_db(owner["family_id"])
            self.assertEqual(db.users.find_one({"_id": kid_id})["theme"], "grape")
            self.assertEqual(db.users.find_one({"_id": owner["user_id"]})["theme"], "ocean")

    def test_family_dashboard_rewards_task_icons_pet_and_columns(self):
        from app.models import create_kid
        self.app.config.update(PARTIAL_NAVIGATION="all", PARTIAL_FORMS=True)
        self.onboard(self.web, "dashboard-ui")
        owner = self.create_family(self.web, "dashboard-ui", "测试家庭")
        self.unlock(self.web, owner["user_id"], "904321")
        with self.app.app_context():
            db = family_db(owner["family_id"])
            kid = create_kid(db, "小甲", None, None, pin="4321", points=8)
            registry().families.update_one({"_id": owner["family_id"]}, {"$set": {"analysis_policy": "free"}})
            rewards = db.rewards.insert_many([
                {"active": i < 5, "title": f"礼物{i}", "cost": i + 1, "emoji": "🎁", "stock_mode": "unlimited"}
                for i in range(6)
            ]).inserted_ids

        def page(path):
            return self.get(self.web, path).get_data(as_text=True)

        home = page("/parent/")
        self.assertIn('data-reward-step="-1"', home)
        self.assertIn('data-reward-step="1"', home)
        self.assertNotIn("rotation-toggle", home)
        self.assertIn('class="reward-viewport"', home)
        self.assertIn("rotating-rewards", home)
        rotation = home.split('class="rewards rotating-rewards"')[1].split("</section>")[0]
        self.assertEqual(rotation.count("<div hidden>"), 2)
        self.assertIn("礼物4", home)
        self.assertNotIn("礼物5", home)
        prizes = re.findall(r'<button class="prize"[^>]+>', page("/parent/rewards"))
        self.assertEqual(len(prizes), 6)
        for i, reward in enumerate(rewards):
            prize = next(button for button in prizes if f'preview-redeem-{reward}"' in button)
            self.assertEqual(" disabled" in prize, i == 5)

        tasks = page("/parent/quests").split('id="preview-quest-new"')[1]
        self.assertIn('<select name="emoji">', tasks)
        self.assertIn("🧹 扫地", tasks)
        self.assertIn("🎹 钢琴", tasks)
        path = f"/parent/kid/{kid}/pet"
        self.assertIn('class="formgrid pet-adjust"', page(path))
        self.post(self.web, path, path, action="adopt", species="cat", name="团子")
        pet = page(path)
        self.assertNotIn('class="card pet-card"', pet)
        panel = pet.split('class="card pet-adoption"')[1].split("</section>")[0]
        for action in ("adjust", "adopt"):
            self.assertIn(f'name="action" value="{action}"', panel)
        self.post(self.web, path, path, action="adjust", delta="-3", reason="调整测试")
        self.assertIn("97/100 HP", page(path))
        self.assertIn('class="column-count"', page("/membership/data"))
        self.assertIn('data-privacy-back', page("/privacy"))

    def test_family_release_clock_languages_and_pet_rules(self):
        self.onboard(self.web, "release-notes")
        family = self.create_family(self.web, "release-notes", "测试家庭")
        self.unlock(self.web, family["user_id"], "904321")
        self.post(self.web, "/parent/family/kids", "/parent/family", name="小甲", pin="4321")
        with self.app.app_context():
            db = family_db(family["family_id"])
            kid = db.users.find_one({"role": "kid"})
            db.family_settings.update_one({"_id": "family"}, {"$set": {
                "timezone": "Asia/Shanghai", "pet_rules.ratio_denominator": 3, "pet_rules.ratio_numerator": 2,
            }})
        self.app.config.update(MODERN_UI_FAMILIES={str(family["family_id"])}, PARTIAL_NAVIGATION="all")

        def html(path):
            response = self.get(self.web, path)
            self.assertEqual(response.status_code, 200)
            return response.get_data(as_text=True)

        path = "/parent/kid/" + str(kid["_id"]) + "/pet"
        pet = html(path)
        self.assertIn("每变化 3 分，生命值相应增减 2 点", pet)
        self.assertIn("管理宠物规则", pet)
        self.assertNotIn('class="pet-health"', pet)
        back = re.search(r'href="([^"]*/pet-rules\?kid=[a-f0-9]+)"', pet)[1]
        rules = html(back)
        self.assertIn('href="' + path + '"', rules)
        self.assertIn('<details class="rule-guide">', rules)
        self.assertIn('role="switch" name="enabled"', rules)
        self.assertIn('js/pet-rules.js?v=1', rules)
        self.assertLess(rules.index('name="max_hp"'), rules.index('name="ratio_denominator"'))
        self.assertLess(rules.index('name="ratio_denominator"'), rules.index('name="ratio_numerator"'))
        self.assertRegex(rules, r'name="ratio_denominator"[^>]*value="3"')
        self.assertRegex(rules, r'name="ratio_numerator"[^>]*value="2"')
        self.assertIn("对应 HP", rules)
        self.assertNotIn("每笔积分比例", rules)
        settings = html("/parent/settings")
        self.assertNotIn("多端使用", settings)
        self.assertNotIn("管理宠物规则", settings)
        self.assertLess(settings.index("settings-pro"), settings.index("<h2>家庭设置"))
        self.assertIn('data-clock-zone="Asia/Shanghai"', settings)
        self.assertRegex(settings, r"\d{4}年\d{2}月\d{2}日 \d{2}:\d{2} 星期[一二三四五六日]")
        self.assertNotIn("🌐", settings)
        for page in (settings, html("/privacy")):
            self.assertIn('class="locale-trigger"', page)
            self.assertIn('class="locale-list"', page)
            self.assertGreaterEqual(page.count('class="locale-label"><svg'), 3)
            self.assertNotIn("㊥", page)
            self.assertNotIn("Ⓐ", page)
        self.assertIn("Web 服务", settings)
        self.assertIn("鸿蒙应用 1.0.29", settings)
        self.assertIn("鸿蒙应用 1.0.28", settings)
        for note in RELEASE_NOTES[0][2] + HARMONY_RELEASES[VERSION_LABEL][1]:
            self.assertIn(note, settings)
        self.assertIn('data-release-filter="web" aria-pressed="true"', settings)
        self.assertIn('<strong>' + VERSION_LABEL + '</strong>', settings)
        about_title = f"<h3><span>Questly</span> <strong>{VERSION_LABEL}</strong></h3>"
        self.assertIn(about_title, settings)
        self.assertNotIn("系统版本", settings)
        self.assertEqual(VERSION_LABEL, RELEASE_NOTES[0][0])
        self.assertNotIn("1.23.4", settings)
        self.assertNotIn("1.7.6", settings)
        self.web.set_cookie("questly_locale", "en", domain="questly.test")
        english = html("/parent/settings")
        articles = re.findall(r'<details data-platform="web".*?</details>', english, re.S)
        self.assertEqual(len(articles), len(RELEASE_NOTES))
        for article, (version, _, notes) in zip(articles, RELEASE_NOTES):
            self.assertIn(version, article)
            self.assertEqual(article.count("<li>"), len(notes))
            self.assertNotRegex(article, r"HarmonyOS app \d+\.\d+\.\d+")
            self.assertNotRegex(article, r"[\u4e00-\u9fff]")
        by_version = {release[0]: article for release, article in zip(RELEASE_NOTES, articles)}
        self.assertNotIn("1.23.4", by_version)
        self.assertNotIn("1.7.6", by_version)
        self.assertEqual(__version__, "1.0.6-beta")
        self.assertEqual(VERSION_LABEL, "1.0.6 Beta")
        self.assertEqual(RELEASE_NOTES[0][1].isoformat(), "2026-12-19")
        latest = by_version[VERSION_LABEL]
        self.assertIn('datetime="2026-12-19"', latest)
        native_logs = re.findall(r'<details data-platform="harmony".*?</details>', english, re.S)
        self.assertEqual(len(native_logs), len(HARMONY_RELEASES))
        for article, (version, notes) in zip(native_logs, HARMONY_RELEASES.values()):
            self.assertIn("HarmonyOS app " + version, article)
            self.assertNotIn("<time", article)
            self.assertEqual(article.count("<li>"), len(notes))
            self.assertNotRegex(article, r"[\u4e00-\u9fff]")
        for phrase in ("Swipe inward", "installed app version", "native bottom navigation", "retrying manually"):
            self.assertIn(phrase, native_logs[0])
        for phrase in ("release notes", "PIN keypad", "family API", "original request ID", "test invitations"):
            self.assertIn(phrase, latest)
        native_log = native_logs[1]
        for phrase in ("fingerprint or face", "bottom left", "fingerprint takes priority"):
            self.assertIn(phrase, native_log)
        for phrase in ("My account", "parent PIN", "selected child", "loading message", "external port"):
            self.assertIn(phrase, by_version["1.0.5 Beta"])
        for phrase in ("load older notifications", "confirm delivery", "Manage tasks", "drafts",
                       "savings goal", "arrow keys", "child’s name", "English headings"):
            self.assertIn(phrase, by_version["1.0.4 Beta"])
        prior = by_version["1.0.3 Beta"]
        self.assertIn('datetime="2026-12-18"', prior)
        for phrase in ("unread messages", "older task and reward notifications", "points-to-HP conversion"):
            self.assertIn(phrase, prior)
        previous = by_version["1.0.2 Beta"]
        self.assertIn('datetime="2026-12-18"', previous)
        for phrase in ("repeat schedule", "HP limit", "slow connections", "Pet banners",
                       "12 pixels", "Data view or History"):
            self.assertIn(phrase, previous)
        update = by_version["1.0.1 Beta"]
        for phrase in ("savings goal", "reward orders", "all children", "Daily points earned",
                       "pet’s health", "dinosaur", "About screen"):
            self.assertIn(phrase, update)
        beta = by_version["1.0.0 Beta"]
        for phrase in ("first public beta", "weekly quests", "7 or 30 days", "rewards", "virtual pet", "HarmonyOS"):
            self.assertIn(phrase, beta)
        self.assertIn(about_title, english)
        self.assertNotIn("System version", english)
        self.assertNotIn("HarmonyOS app version <strong>", english)
        for agent, reported in [("QuestlyHarmony/1.0.21 QuestlyHuaweiEmbed", "1.0.21"),
                                ("QuestlyHarmony/1.0.20 QuestlyHuaweiEmbed", "1.0.20"),
                                ("QuestlyHarmony QuestlyHuaweiEmbed", "Not reported"),
                                ("QuestlyHarmony/invalid", "Not reported")]:
            native = self.web.get("/parent/settings", base_url=HOST, headers={"User-Agent": agent}).get_data(as_text=True)
            self.assertIn(about_title, native)
            self.assertNotIn("System version", native)
            self.assertIn(f"HarmonyOS app version <strong>{reported}</strong>", native)

    def test_parent_pet_navigation_keeps_the_selected_child_and_has_full_page_fallback(self):
        self.app.config["PARTIAL_NAVIGATION"] = "all"
        self.onboard(self.web, "pet-nav")
        family = self.create_family(self.web, "pet-nav", "宠物家庭")
        self.unlock(self.web, family["user_id"], "904321")
        for name in ("小甲", "小乙"):
            self.post(self.web, "/parent/family/kids", "/parent/family", name=name, pin="4321")
        with self.app.app_context():
            kids = list(family_db(family["family_id"]).users.find({"role": "kid"}))
        self.assertEqual(len(kids), 2)
        for kid in kids:
            path = f'/parent/kid/{kid["_id"]}/pet'
            pet_name = "团子" + kid["name"]
            adopted = self.post(self.web, path, path, action="adopt", species="cat", name=pet_name)
            self.assertEqual(adopted.location, path)
            for agent in ("Browser", "QuestlyHarmony"):
                headers = {"User-Agent": agent}
                full = self.web.get(f'/parent/?kid={kid["_id"]}', base_url=HOST, headers=headers)
                html = full.get_data(as_text=True)
                for marker in ('data-preview-key="pet"', 'class="petpill"'):
                    link = re.search(r'<a\b[^>]*' + marker + r'[^>]*>', html)[0]
                    self.assertIn('data-partial-link="parent.kid_pet"', link)
                    self.assertIn(f'href="{path}"', link)
                scope = re.search(r'data-partial-scope="([^"]+)"', html)[1]
                direct = self.web.get(path, base_url=HOST, headers=headers).get_data(as_text=True)
                self.assertIn(f'data-partial-scope="{scope}"', direct)
                self.assertIn('id="preview-sidebar"', direct)
                headers["X-Questly-Partial"] = "main-v1"
                page = self.web.get(path, base_url=HOST, headers=headers).json
                self.assertEqual(page["scope"], scope)
                self.assertEqual(page["nav"]["page"], "parent.kid_pet")
                self.assertEqual(page["nav"]["previewKey"], "pet")
                self.assertIn(pet_name, page["mainHtml"])
                self.assertNotIn('id="preview-sidebar"', page["mainHtml"])
                self.assertNotIn('class="preview-header"', page["mainHtml"])
        for config in ({"PARTIAL_NAVIGATION": "off"},
                       {"PARTIAL_NAVIGATION": "all", "MODERN_UI_FAMILIES": set()}):
            self.app.config.update(config)
            self.assertEqual(self.web.get(path, base_url=HOST, headers=headers).mimetype, "text/html")

    def test_family_task_scopes_and_child_switch_targets(self):
        self.app.config.update(PARTIAL_NAVIGATION="all")
        self.onboard(self.web, "family-menu")
        owner = self.create_family(self.web, "family-menu", "多孩子家庭")
        self.unlock(self.web, owner["user_id"], "904321")
        for name in ("小甲", "小乙"):
            self.post(self.web, "/parent/family/kids", "/parent/family", name=name, pin="4321", points="8")
        with self.app.app_context():
            db = family_db(owner["family_id"])
            a, b = [db.users.find_one({"name": name})["_id"] for name in ("小甲", "小乙")]
            quest_id = db.quests.insert_many([
                {"title": title, "active": True, "points": 5, "repeat": "once", "assigned_to": ids}
                for title, ids in (("共同任务", []), ("甲的任务", [a]), ("乙的任务", [b]))
            ]).inserted_ids[0]
            db.quest_claims.insert_one({"kid_id": a, "quest_id": quest_id, "status": "approved",
                                        "period": period_key("once", now()), "created_at": now()})
            registry().families.update_one({"_id": owner["family_id"]}, {"$set": {"analysis_policy": "free"}})

        def page(url):
            return self.web.get(url, base_url=HOST, headers={"X-Questly-Partial": "main-v1"}).json["mainHtml"]

        for url in ("/parent/quests", f"/parent/quests?kid={a}", "/parent/approvals",
                    f"/parent/approvals?kid={b}", f"/parent/kid/{a}?tab=history"):
            with self.subTest(default_scope=url):
                self.assertIn("<b>所有</b>", self.get(self.web, url).get_data(as_text=True))
                self.assertIn("<b>所有</b>", page(url))
        tasks = page(f"/parent/quests?kid={a}")
        new_task = tasks.split('id="preview-quest-new"')[1].split('</dialog>')[0]
        self.assertIn("data-all-children checked", new_task)
        self.assertIn('class="quest-summary"', new_task)
        self.assertIn('<details class="task-extras">', new_task)
        self.assertIn('data-times-title>每日次数</span>', new_task)
        for label in ("每日次数", "每周次数", "总次数"):
            self.assertIn(f'data-times-label="{label}"', new_task)
        self.assertLess(new_task.index("quest-audience"), new_task.index("task-extras"))
        self.assertLess(new_task.index("task-extras"), new_task.index("quest-summary"))
        with self.app.app_context():
            db = family_db(owner["family_id"])
            db.quests.update_one({"title": "甲的任务"}, {"$set": {"description": "准备材料"}})
            steps = [{"id": "one", "text": "第一步"}, {"id": "two", "text": "第二步"}]
            db.quests.update_one({"title": "乙的任务"}, {"$set": {"subtasks": steps}})
        editors = page("/parent/quests")
        self.assertEqual(editors.count('<details class="task-extras" open>'), 2)
        self.assertEqual(editors.count('<details class="task-extras">'), 2)
        self.assertIn("第一步\n第二步</textarea>", editors)
        self.assertIn('value="准备材料"', editors)
        self.assertIn('data-times-title>总次数</span>', editors)
        self.assertIn(f'value="{a}" data-name="小甲" checked', tasks)
        self.assertIn("乙的任务", tasks)
        self.assertIn(f'/parent/quests?kid={a}&amp;show=child', tasks)
        single = page(f"/parent/quests?kid={a}&show=child")
        self.assertIn("甲的任务", single)
        self.assertNotIn("乙的任务", single)
        combined = page(f"/parent/quests?kid={a}&show=all")
        self.assertIn("乙的任务", combined)
        self.assertIn("甲的任务", combined)
        self.assertEqual(combined.count(f'id="quest-shared-{quest_id}"'), 1)
        self.assertNotIn('class="task-member"', combined)
        self.assertIn("小甲 · 已完成", combined)
        self.assertNotIn("所有孩子适用", combined)
        self.assertNotIn("shared-heading", combined)
        self.assertIn("<small>所有孩子 · 仅一次</small>", combined)
        self.assertIn(f'data-preview-dialog="proxy-shared-{quest_id}"', combined)
        self.assertEqual(combined.count('class="portrait portrait-all"'), 2)
        self.assertEqual(page("/parent/approvals?show=all").count('class="portrait portrait-all"'), 2)
        self.assertNotIn("管理家庭与孩子", combined)
        self.assertEqual(combined.count(f'id="preview-quest-{quest_id}"'), 1)
        self.assertIn(f'name="next" value="/parent/quests?kid={a}&amp;show=all"', combined)
        path = f"/parent/kid/{a}"
        self.assertIn(f'href="/parent/kid/{b}/pet"', page(path + "/pet"))
        self.assertIn(f'href="/parent/kid/{b}?days=30"', page(path + "?days=30"))
        self.assertNotIn("<b>所有</b>", page(path))
        self.assertNotIn("<b>所有</b>", page(path + "/pet"))
        self.assertEqual(page(path + "?tab=history").count("初始积分"), 2)
        self.assertEqual(page(path + "?tab=history&show=child").count("初始积分"), 1)
        self.assertEqual(page(path + "?tab=history&show=all").count("初始积分"), 2)
        trend = self.web.get(path + "?days=30", base_url=HOST, headers={"X-Questly-Partial": "wallet-v1"}).json
        self.assertIn('class="card trend"', trend["trend"])
        self.assertNotIn('class="hero"', trend["trend"])

        for view in ("current", "manage"):
            child_tasks = page(f"/parent/quests?kid={b}&show=child&view={view}")
            new = child_tasks.split('id="preview-quest-new"')[1].split('</dialog>')[0]
            self.assertIn(f'value="{b}" data-name="小乙" checked', new)
            self.assertNotIn("data-all-children checked", new)
            self.assertIn('name="audience_required"', new)
            shared = child_tasks.split(f'id="preview-quest-{quest_id}"')[1].split("</dialog>")[0]
            self.assertIn("data-all-children checked", shared)

        path = "/parent/quests"
        for fields in ({}, {"assigned_to": "bad-id"}, {"assigned_to": str(a), "all_children": "1"},
                       {"assigned_to": str(ObjectId())}):
            self.post(self.web, path, path, title="无效分配", audience_required="1", **fields)
        self.post(self.web, path, path, title="明确全家", audience_required="1", all_children="1")
        self.post(self.web, path, path, title="仅乙", audience_required="1", assigned_to=str(b))
        with self.app.app_context():
            db = family_db(owner["family_id"])
            self.assertIsNone(db.quests.find_one({"title": "无效分配"}))
            self.assertEqual(db.quests.find_one({"title": "明确全家"})["assigned_to"], [])
            saved = db.quests.find_one({"title": "仅乙"})
            self.assertEqual(saved["assigned_to"], [b])
        self.post(self.web, f"/parent/quests/{saved['_id']}", path, audience_required="1", action="save")
        with self.app.app_context():
            self.assertEqual(family_db(owner["family_id"]).quests.find_one({"_id": saved["_id"]})["assigned_to"], [b])

        home = self.get(self.web, f"/parent/?kid={b}&days=30").get_data(as_text=True)
        self.assertIn(f'href="/membership/data?kid={b}"', home)
        self.assertIn(f'data-wallet-url="/parent/?kid={a}&amp;days=30"', home)
        table = page(f"/membership/data?kid={b}")
        self.assertEqual(table.count(f'name="kid" value="{b}"'), 2)
        self.assertIn("小甲", table)
        self.assertIn("小乙", table)
        unknown = str(ObjectId())
        stale = page(f"/membership/data?kid={unknown}")
        self.assertIn("之前选择的孩子已不可用", stale)
        self.assertNotIn(unknown, stale)

    def test_parent_submits_for_assigned_child_once_and_waits_for_approval(self):
        from app.models import create_kid
        self.app.config.update(PARTIAL_NAVIGATION="all", PARTIAL_FORMS=True)
        self.onboard(self.web, "proxy-parent")
        owner = self.create_family(self.web, "proxy-parent", "代提交家庭")
        self.unlock(self.web, owner["user_id"], "904321")
        with self.app.app_context():
            db = family_db(owner["family_id"])
            a = create_kid(db, "小甲", None, None, pin="4321", points=8)
            b = create_kid(db, "小乙", None, None, pin="4322")
            task = db.quests.insert_one({"title": "画画", "emoji": "🎨", "active": True, "repeat": "once",
                                         "times_per_period": 2, "assigned_to": [a], "points": 6}).inserted_id
        path = f"/parent/quests?kid={a}"
        page = self.get(self.web, path).get_data(as_text=True)
        dialog = page.split(f'id="proxy-{a}-{task}"')[1].split("</dialog>")[0]
        data = dict(re.findall(r'name="([^"]+)" value="([^"]*)"', dialog))
        headers = {"X-Questly-Partial": "form-v1", "X-Questly-Scope": data["member_scope"]}

        def submit(**fields):
            return self.web.post(f"/parent/quests/{task}/submit", base_url=HOST, headers=headers,
                                 data={**data, "submit_note": "完成了", **fields})

        for invalid in ({"kid_id": b}, {"kid_id": ObjectId()}, {"kid_id": owner["user_id"]},
                        {"member_scope": ""}, {"period": "yesterday"}, {"idempotency_key": ""},
                        {"submit_note": "x" * 241}):
            self.assertEqual(submit(**invalid).status_code, 422)
        with self.app.app_context():
            db.users.update_one({"_id": a}, {"$set": {"status": "inactive"}})
            self.assertEqual(submit().status_code, 422)
            db.users.update_one({"_id": a}, {"$set": {"status": "active"}})
            db.quests.update_one({"_id": task}, {"$set": {"subtasks": [{"id": "a", "text": "检查"}]}})
            self.assertEqual(submit().status_code, 422)
            db.quests.update_one({"_id": task}, {"$unset": {"subtasks": ""}})
            self.assertEqual(submit().status_code, 200)
            self.assertEqual(submit().status_code, 200)
            self.assertEqual(submit(idempotency_key="b" * 32).status_code, 422)
            self.assertEqual(db.quest_claims.count_documents({"quest_id": task}), 1)
            claim = db.quest_claims.find_one({"quest_id": task})
            self.assertEqual((claim["status"], claim["kid_id"], claim["submit_note"]), ("pending", a, "完成了"))
            self.assertEqual(claim["submitted_by_parent_id"], owner["user_id"])
            self.assertEqual(db.users.find_one({"_id": a})["points"], 8)
        page = self.get(self.web, path).get_data(as_text=True)
        self.assertIn('disabled>待审核</button>', page)
        self.assertNotIn(f'id="proxy-{a}-{task}"', page)

    def test_home_reward_confirmation_uses_selected_child_and_returns_home(self):
        from app.models import create_kid
        self.app.config.update(PARTIAL_NAVIGATION="all", KID_PARTIAL_NAVIGATION="all", PARTIAL_FORMS=True)
        self.onboard(self.web, "home-checkout")
        owner = self.create_family(self.web, "home-checkout", "兑换测试")
        self.unlock(self.web, owner["user_id"], "904321")
        with self.app.app_context():
            db = family_db(owner["family_id"])
            a = create_kid(db, "小甲", None, None, pin="4321", points=20)
            b = create_kid(db, "小乙", None, None, pin="4322", points=8)
            gift, expensive, empty = db.rewards.insert_many([
                {"active": True, "title": "拼图", "emoji": "🧩", "cost": 4, "stock_mode": "fixed", "stock": 2},
                {"active": True, "title": "绘本", "emoji": "📚", "cost": 9, "stock_mode": "unlimited"},
                {"active": True, "title": "积木", "emoji": "🧱", "cost": 2, "stock_mode": "fixed", "stock": 0},
            ]).inserted_ids

        def dialog(html, item):
            return html.split(f'id="preview-redeem-{item}"')[1].split("</dialog>")[0]

        path = f"/parent/?kid={b}"
        home = self.get(self.web, path).get_data(as_text=True)
        self.assertNotIn("data-reward-step", home)
        self.assertNotIn('<a class="prize"', home)
        self.assertIn(f'data-preview-dialog="preview-redeem-{gift}"', home)
        for item, reason in ((empty, "已兑完"), (expensive, "还差 1 分")):
            panel = dialog(home, item)
            self.assertIn(reason, panel)
            self.assertNotIn('method="post"', panel)
        panel = dialog(home, gift)
        action = f"/parent/kid/{b}/rewards/{gift}/redeem"
        self.assertIn(f'action="{action}"', panel)
        fields = dict(re.findall(r'name="([^"]+)" value="([^"]*)"', panel))
        headers = {"X-Questly-Partial": "form-v1", "X-Questly-Scope": fields["member_scope"]}
        for _ in range(2):
            result = self.web.post(action, data=fields, headers=headers, base_url=HOST)
            self.assertEqual((result.status_code, result.json["location"]), (200, path))

        kid_client = self.app.test_client()
        self.post(kid_client, "/login", "/login", identity="home-checkout", password=PASSWORD)
        self.unlock(kid_client, a, "4321")
        panel = dialog(self.get(kid_client, "/me/").get_data(as_text=True), gift)
        self.assertIn("申请兑换", panel)
        self.assertNotIn("/parent/", panel)
        buy = f"/me/shop/{gift}/buy"
        self.assertIn(f'action="{buy}"', panel)
        fields = dict(re.findall(r'name="([^"]+)" value="([^"]*)"', panel))
        self.assertEqual(self.post(kid_client, buy, "/me/", **fields).location, "/me/")
        with self.app.app_context():
            self.assertEqual(db.users.find_one(a)["points"], 16)
            self.assertEqual(db.users.find_one(b)["points"], 4)
            self.assertEqual(db.redemptions.count_documents({"status": "pending"}), 2)
        self.assertIn("已兑完", dialog(self.get(self.web, path).get_data(as_text=True), gift))
        with self.app.app_context():
            order = db.redemptions.find_one({"kid_id": b})
            notice = db.notifications.find_one({"redemption_id": order["_id"]})
        detail = self.get(self.web, f"/parent/news?notice={notice['_id']}").get_data(as_text=True)
        self.assertIn(f'preview-r-{order["_id"]}-approve', detail)
        self.assertIn("确认交付", detail)
        with self.app.app_context():
            self.assertEqual(db.users.find_one(b)["points"], 4)
            self.assertEqual(db.redemptions.find_one(order["_id"])["status"], "pending")

    def test_redemption_hp_rule_defaults_opt_out_and_child_checkout(self):
        from app.models import create_kid
        from app.services.pets import pet_rules_for
        from app.services.redemptions import decide_redemption, redeem
        self.onboard(self.web, "pet-store")
        owner = self.create_family(self.web, "pet-store", "兑换规则")
        self.unlock(self.web, owner["user_id"], "904321")
        page = "/parent/pet-rules"
        with self.app.app_context():
            db = family_db(owner["family_id"])
            uid = create_kid(db, "小甲", None, None, pin="4321", points=40)
            kid, actor = db.users.find_one(uid), db.users.find_one(owner["user_id"])
            reward = {"active": True, "cost": 8, "title": "绘本", "emoji": "📚"}
            db.rewards.insert_one(reward)
            defaults = ["quest", "parent_award", "parent_deduct"]
            self.assertIn("redeem", pet_rules_for(db)["apply_kinds"])
            # Old defaults gain the new choice, an existing custom selection stays as saved.
            db.family_settings.update_one({"_id": "family"}, {"$set": {"pet_rules.apply_kinds": ["quest"]},
                                                             "$unset": {"pet_rules.kinds_version": ""}})
            self.assertEqual(pet_rules_for(db)["apply_kinds"], ["quest"])
            db.family_settings.update_one({"_id": "family"}, {"$set": {"pet_rules.apply_kinds": defaults}})
        self.assertIn('value="redeem" checked', self.get(self.web, page).get_data(as_text=True))

        def save(kinds, enabled="1"):
            result = self.post(self.web, page, page, max_hp="100", ratio_numerator="2", ratio_denominator="3",
                               apply_kinds=kinds, enabled=enabled, reason="测试联动")
            self.assertEqual(result.status_code, 302)

        save(defaults)
        self.assertNotIn('value="redeem" checked', self.get(self.web, page).get_data(as_text=True))
        with self.app.app_context():
            self.assertEqual(pet_rules_for(db)["apply_kinds"], defaults)
            unlinked, error = redeem(db, kid, reward)
            self.assertIsNone(error)
        save(["redeem"], enabled="")
        with self.app.app_context():
            second, error = redeem(db, kid, reward)
            self.assertIsNone(error)
            self.assertEqual(db.pet_events.count_documents({"kid_id": uid}), 0)
        save(["redeem", "refund", "opening_balance"])
        with self.app.app_context():
            self.assertEqual(pet_rules_for(db)["apply_kinds"], ["redeem"])
            db.pets.update_one({"kid_id": uid}, {"$set": {"hp": 32}})
            for order in (unlinked, second):
                decide_redemption(db, order["_id"], False, actor)
            self.assertEqual(db.pets.find_one({"kid_id": uid})["hp"], 32)
        self.post(self.web, "/switch", "/parent/")
        self.unlock(self.web, uid, "4321")
        self.assertIn("生命值 <strong>32 → 27</strong>", self.get(self.web, "/me/shop").get_data(as_text=True))
        self.post(self.web, f"/me/shop/{reward['_id']}/buy", "/me/shop", quoted_cost="8", idempotency_key="a"*32)
        with self.app.app_context():
            order = db.redemptions.find_one({"status": "pending"})
            self.assertEqual(db.pets.find_one({"kid_id": uid})["hp"], 27)
            self.assertEqual(db.transactions.find_one(order["debit_transaction_id"])["pet_effect"]["applied_hp_delta"], -5)
            decide_redemption(db, order["_id"], True, actor)
            self.assertEqual(db.pets.find_one({"kid_id": uid})["hp"], 27)
            self.assertEqual(db.pet_events.count_documents({"kid_id": uid}), 1)

    def test_redemption_hp_refund_uses_original_loss_and_pet(self):
        from app.models import create_kid
        from app.services.pets import adopt_pet
        from app.services.redemptions import decide_redemption, redeem
        self.onboard(self.web, "hp-refund")
        owner = self.create_family(self.web, "hp-refund", "原宠物")
        with self.app.app_context():
            db = family_db(owner["family_id"])
            uid = create_kid(db, "小甲", None, None, pin="4321", points=40)
            kid, actor = db.users.find_one(uid), db.users.find_one(owner["user_id"])
            reward = {"active": True, "cost": 8, "title": "绘本"}
            db.rewards.insert_one(reward)
            pet = db.pets.find_one({"kid_id": uid})
            db.pets.update_one({"_id": pet["_id"]}, {"$set": {"hp": 3}})
            order, error = redeem(db, kid, reward, idempotency_key="clamped")
            self.assertIsNone(error)
            self.assertTrue(redeem(db, kid, reward, idempotency_key="clamped")[0]["replayed"])
            event = db.pet_events.find_one({"transaction_id": order["debit_transaction_id"]})
            self.assertEqual((event["source_id"], event["hp_after"], event["applied_hp_delta"]), (order["_id"], 0, -3))
            self.assertEqual(db.pets.find_one(pet["_id"])["status"], "recover")
            replacement, error = adopt_pet(db, kid, "小白", "rabbit", actor)
            self.assertIsNone(error)
            db.pets.update_one({"_id": replacement["_id"]}, {"$set": {"hp": 50}})
            db.family_settings.update_one({"_id": "family"}, {"$set": {"pet_rules.ratio_numerator": 8,
                                                                      "pet_rules.enabled": False}})
            refund = decide_redemption(db, order["_id"], False, actor)
            self.assertIsNone(decide_redemption(db, order["_id"], False, actor))
            self.assertEqual(db.users.find_one(uid)["points"], 40)
            self.assertEqual(db.pets.find_one(pet["_id"])["hp"], 3)
            self.assertEqual(db.pets.find_one(replacement["_id"])["hp"], 50)
            self.assertEqual(db.transactions.find_one(refund["refund_transaction_id"])["pet_effect"]["applied_hp_delta"], 3)
            self.assertEqual(db.pet_events.count_documents({"kid_id": uid}), 2)

    def test_parent_redeems_once_for_selected_child_and_can_refund(self):
        from app.models import create_kid
        self.app.config.update(PARTIAL_NAVIGATION="all", PARTIAL_FORMS=True, KID_PARTIAL_NAVIGATION="all")
        self.onboard(self.web, "redeem-parent")
        owner = self.create_family(self.web, "redeem-parent", "兑换家庭")
        self.unlock(self.web, owner["user_id"], "904321")
        with self.app.app_context():
            db = family_db(owner["family_id"])
            a = create_kid(db, "小甲", None, None, pin="4321", points=40)
            b = create_kid(db, "小乙", None, None, pin="4322", points=20)
            reward = db.rewards.insert_one({"active": True, "cost": 8, "stock": 1, "stock_mode": "fixed",
                                            "title": "绘本", "emoji": "📚"}).inserted_id

        path = f"/parent/rewards?kid={b}"
        html = self.get(self.web, path).get_data(as_text=True)
        header = html.split('<header class="preview-header">')[1].split("</header>")[0]
        self.assertLess(header.index("data-preview-approval-dot"), header.index("data-navigation-unread"))
        self.assertIn('/parent/approvals?show=all', header)
        self.assertNotIn("/parent/news", html.split('id="preview-role"')[1])
        self.assertIn("积分 <strong>20 → 12</strong>", html)
        self.assertIn("生命值 <strong>100 → 92</strong>", html)
        self.assertEqual(html.count('id="preview-reward-edit"'), 1)
        self.assertIn("data-checkout", html)
        response = self.web.get(path, base_url=HOST, headers={"X-Questly-Partial": "main-v1"})
        self.assertRegex(response.headers["Server-Timing"], r"^app;dur=[0-9.]+$")
        self.assertRegex(response.headers["X-Questly-Request"], r"^[0-9a-f]{16}$")
        dialog = html.split(f'id="preview-redeem-{reward}"')[1].split("</dialog>")[0]
        action = f"/parent/kid/{b}/rewards/{reward}/redeem"
        self.assertIn(f'action="{action}"', dialog)
        data = dict(re.findall(r'name="([^"]+)" value="([^"]*)"', dialog))
        headers = {"X-Questly-Partial": "form-v1", "X-Questly-Scope": data["member_scope"]}

        def submit(kid=b, **fields):
            return self.web.post(f"/parent/kid/{kid}/rewards/{reward}/redeem", base_url=HOST,
                                 data={**data, **fields}, headers=headers)

        for invalid in ({"quoted_cost": "9"}, {"quoted_cost": ""}, {"idempotency_key": ""},
                        {"member_scope": "stale"}, {"kid": ObjectId()}, {"kid": owner["user_id"]}):
            self.assertEqual(submit(**invalid).status_code, 422)
        with self.app.app_context():
            for changes in ({"active": False}, {"active": True, "stock": 0}):
                db.rewards.update_one({"_id": reward}, {"$set": changes})
                self.assertEqual(submit().status_code, 422)
            db.rewards.update_one({"_id": reward}, {"$set": {"stock": 1}})
            db.users.update_one({"_id": b}, {"$set": {"status": "inactive"}})
            self.assertEqual(submit().status_code, 422)
            db.users.update_one({"_id": b}, {"$set": {"status": "active", "points": 2}})
            self.assertEqual(submit().status_code, 422)
            db.users.update_one({"_id": b}, {"$set": {"points": 20}})
            self.assertEqual(db.rewards.find_one(reward)["stock"], 1)
            self.assertEqual(db.redemptions.count_documents({}), 0)
        for _ in range(2):
            result = submit()
            self.assertEqual((result.status_code, result.json["location"]), (200, path))
        self.assertEqual(submit(kid=a).status_code, 422)
        with self.app.app_context():
            self.assertEqual(db.redemptions.count_documents({}), 1)
            order = db.redemptions.find_one()
            self.assertEqual((order["kid_id"], order["status"], order["requested_by_id"]),
                             (b, "pending", owner["user_id"]))
            self.assertEqual(db.transactions.find_one(order["debit_transaction_id"])["actor_id"], owner["user_id"])
            self.assertEqual(db.users.find_one(a)["points"], 40)
            self.assertEqual(db.users.find_one(b)["points"], 12)
            self.assertEqual(db.pets.find_one({"kid_id": b})["hp"], 92)
            self.assertEqual(db.pet_events.count_documents({"kid_id": b}), 1)
            self.assertEqual(db.rewards.find_one(reward)["stock"], 0)
            self.assertEqual(db.notifications.count_documents({"event": "approval_waiting"}), 1)
        news = self.web.get("/parent/news", base_url=HOST, headers={"X-Questly-Partial": "main-v1"}).json
        self.assertIn("绘本", news["mainHtml"])
        self.assertEqual((news["nav"]["unread"], news["nav"]["approvals"]), (0, 1))
        self.post(self.web, f"/parent/approvals/redemption/{order['_id']}", path,
                  decision="reject", quoted_refund="8")
        with self.app.app_context():
            self.assertEqual(db.users.find_one(b)["points"], 20)
            self.assertEqual(db.pets.find_one({"kid_id": b})["hp"], 100)
            self.assertEqual(db.rewards.find_one(reward)["stock"], 1)

        self.post(self.web, "/switch", "/parent/")
        self.unlock(self.web, b, "4322")
        self.assertEqual(submit().status_code, 403)
        for page in ("/me/", "/me/stuff"):
            period = self.web.get(page + "?days=30", base_url=HOST, headers={"X-Questly-Partial": "wallet-v1"}).json
            self.assertEqual((period["kid"], period["days"]), (str(b), 30))
            self.assertNotIn("mainHtml", period)

    def test_reward_editor_rejects_a_stale_inventory_form(self):
        self.onboard(self.web, "inventory-edit")
        family = self.create_family(self.web, "inventory-edit", "库存家庭")
        self.unlock(self.web, family["user_id"], "904321")
        with self.app.app_context():
            db = family_db(family["family_id"])
            reward_id = db.rewards.insert_one({
                "title": "礼物", "cost": 10, "active": True, "stock": 0,
                "stock_mode": "fixed", "stock_generation": 1, "stock_revision": 0,
            }).inserted_id
        rewards_url = "/parent/rewards"
        submit = f"{rewards_url}/{reward_id}"
        page = self.get(self.web, rewards_url).get_data(as_text=True)
        self.assertRegex(page, r'name="stock" min="0" max="9999" value="0"')
        payload = {"stock_mode": "fixed", "stock": "3", "cost": "12", "stock_revision": "0"}
        self.post(self.web, submit, rewards_url, **payload)
        self.post(self.web, submit, rewards_url, **{**payload, "stock": "7"})
        with self.app.app_context():
            reward = db.rewards.find_one(reward_id)
            self.assertEqual((reward["cost"], reward["stock"], reward["stock_generation"]), (12, 3, 2))
        self.assertIn(f'aria-controls="reward-menu-{reward_id}"', page)
        self.post(self.web, submit, rewards_url, action="toggle")
        self.assertIn("库存或奖励资料已更新", self.get(self.web, rewards_url).get_data(as_text=True))
        self.post(self.web, submit, rewards_url, action="toggle", stock_revision="1")
        hidden = self.get(self.web, rewards_url).get_data(as_text=True)
        self.assertIn("已下架「礼物」。", hidden)
        self.assertIn(f'form="reward-toggle-{reward_id}-2"', hidden)
        self.post(self.web, submit, rewards_url, action="toggle", stock_revision="2", undo="1")
        self.assertIn("已上架「礼物」。", self.get(self.web, rewards_url).get_data(as_text=True))
        self.post(self.web, submit, rewards_url, action="toggle", stock_revision="2", undo="1")
        self.assertIn("库存或奖励资料已更新", self.get(self.web, rewards_url).get_data(as_text=True))
        with self.app.app_context():
            reward = db.rewards.find_one(reward_id)
            self.assertEqual((reward["active"], reward["stock"], reward["stock_revision"]), (True, 3, 3))

    def test_manual_award_uses_signed_form_scope_and_deduplicates_submissions(self):
        self.onboard(self.web, "award-scope")
        family = self.create_family(self.web, "award-scope", "积分家庭")
        self.unlock(self.web, family["user_id"], "904321")
        self.post(self.web, "/parent/family/kids", "/parent/family", name="小甲", pin="4321")
        html = self.get(self.web, "/parent/").get_data(as_text=True)
        fields = {name: re.search(fr'name="{name}" value="([^"]+)"', html)[1]
                  for name in ("_csrf", "member_scope", "idempotency_key")}
        fields["kid_id"] = re.search(r'<select name="kid_id"><option value="([^"]+)"[^>]+ selected>', html)[1]
        with self.app.app_context():
            db = family_db(family["family_id"])
            db.family_settings.update_one({"_id": "family"}, {"$set": {"points_rules.max_manual_delta": 10}})
        updated = self.get(self.web, "/parent/").get_data(as_text=True)
        self.assertIn('name="amount" value="10" min="1" max="10"', updated)
        with patch.dict(self.app.config, MODERN_UI_FAMILIES=set()):
            classic = self.get(self.web, "/parent/").get_data(as_text=True)
            self.assertIn('name="amount" min="1" max="10"', classic)
            self.assertIn(f'name="kid_id" value="{fields["kid_id"]}"', classic)
        self.assertNotIn('name="amount" value="25"', updated)
        award = {**fields, "amount": "10", "reason": "阅读"}
        for invalid in ("-5", "11", "3.5", "0"):
            self.web.post("/parent/award", data={**award, "amount": invalid}, base_url=HOST)
        with self.app.app_context():
            self.assertEqual(db.transactions.count_documents({}), 0)
        for data in ({**award, "member_scope": "outdated"}, award, award, {**award, "amount": "11"}):
            self.web.post("/parent/award", data=data, base_url=HOST)
        with self.app.app_context():
            db = family_db(family["family_id"])
            kid = db.users.find_one({"role": "kid"})
            self.assertEqual(kid["points"], 10)
            self.assertEqual(db.transactions.count_documents({"kid_id": kid["_id"]}), 1)
            self.assertEqual(db.notifications.count_documents({
                "user_id": kid["_id"], "event": "points_awarded",
            }), 1)

    def test_parent_dashboard_trend_is_child_scoped_without_family_analysis(self):
        self.app.config.update(PARTIAL_NAVIGATION="all", MODERN_UI_FAMILIES=None)
        self.onboard(self.web, "chart-owner")
        family = self.create_family(self.web, "chart-owner", "趋势家庭")
        self.unlock(self.web, family["user_id"], "904321")
        for name in ("小甲", "小乙"):
            self.post(self.web, "/parent/family/kids", "/parent/family", name=name, pin="4321", points="25")
        with self.app.app_context():
            db = family_db(family["family_id"])
            a, b = [db.users.find_one({"name": name})["_id"] for name in ("小甲", "小乙")]
            stamp = now()
            db.transactions.insert_many([
                {"kid_id": a, "kind": kind, "delta": delta, "created_at": stamp - timedelta(days=age)}
                for kind, delta, age in (("quest", 5, 0), ("parent_award", 7, 8), ("parent_deduct", -2, 0),
                                         ("redeem", -3, 2), ("refund", 3, 1), ("quest", 500, 31))
            ])

        path = f"/parent/?kid={a}"
        page = self.get(self.web, path).get_data(as_text=True)
        self.assertIn("积分趋势", page)
        self.assertNotIn("今日任务进度", page)
        self.assertIn("今日任务", page)
        self.assertNotIn("/membership/data", page)
        self.assertEqual(page.count('class="dot"'), 7)
        self.assertIn('class="green">+5</b>', page)
        self.assertIn('class="orange">−5</b>', page)
        wallet = self.get(self.web, f"/parent/kid/{a}").get_data(as_text=True)
        self.assertIn("最近流水", wallet)
        self.assertIn("积分趋势", wallet)
        self.assertNotIn("今日任务进度", wallet)
        self.assertNotIn("/membership/data", wallet)
        self.assertIn('class="green">+5</b>', wallet)
        self.assertIn('class="orange">−5</b>', wallet)
        self.assertEqual(wallet.count('class="dot"'), 7)
        self.assertIn("data-wallet-range>近 7 天<", wallet)
        for days, credit in ((30, 12), (7, 5)):
            result = self.web.get(f"{path}&days={days}", base_url=HOST,
                                  headers={"X-Questly-Partial": "wallet-v1"}).json
            self.assertEqual((result["kid"], result["days"]), (str(a), days))
            self.assertIn(f'class="green">+{credit}</b>', result["trend"])
            self.assertEqual(result["trend"].count('class="dot"'), days)
        self.web.set_cookie("questly_locale", "en", domain="questly.test")
        second = self.web.get(f"/parent/?kid={b}&days=30", base_url=HOST,
                              headers={"X-Questly-Partial": "main-v1"}).json["mainHtml"]
        for text in ("Points trend", "Last 30 days", "Today", "Earned", "Spent", 'class="green">0</b>', 'class="orange">0</b>',
                     "No points earned or spent in this period"):
            self.assertIn(text, second)
        self.assertNotIn("+0", second)
        self.assertNotIn("−0", second)
        self.assertEqual(second.count('class="dot"'), 30)
        self.assertIn(f"kid={a}&amp;days=30", second)

    def test_wallet_for_both_roles_without_analysis_and_with_analysis(self):
        self.onboard(self.web, "wallet-scope")
        owner = self.create_family(self.web, "wallet-scope", "积分账户家庭")
        self.unlock(self.web, owner["user_id"], "904321")
        self.app.config.update(MODERN_UI_FAMILIES={str(owner["family_id"])},
                               PARTIAL_NAVIGATION="all", KID_PARTIAL_NAVIGATION="all")
        self.post(self.web, "/parent/family/kids", "/parent/family", name="小甲", pin="4321", points="25")
        self.post(self.web, "/parent/family/kids", "/parent/family", name="小乙", pin="4322", points="150")
        with self.app.app_context():
            db = family_db(owner["family_id"])
            child = db.users.find_one({"name": "小甲"})
            other = db.users.find_one({"name": "小乙"})
            db.family_settings.update_one({"_id": "family"}, {"$set": {"points_rules.max_manual_delta": 3}})
            db.transactions.update_one({"kid_id": child["_id"]}, {"$set": {"created_at": now() - timedelta(days=9)}})
        path = f"/parent/kid/{child['_id']}"
        html = self.get(self.web, path + "?days=30").get_data(as_text=True)
        self.assertIn('data-wallet-earned>0<', html)
        self.assertIn('data-wallet-net>+25<', html)
        for days, expected in ((7, 0), (30, 25)):
            period = self.web.get(f"{path}?days={days}", base_url=HOST,
                                  headers={"X-Questly-Partial": "wallet-v1"}).json
            self.assertEqual((period["days"], period["net"]), (days, expected))
            self.assertEqual(period["kid"], str(child["_id"]))
            self.assertNotIn("mainHtml", period)
            self.assertEqual(period["trend"].count('class="dot"'), days)
            self.assertEqual(period["trend"].count('name="days"'), 1)
            self.assertIn('class="green">0</b>', period["trend"])
        self.assertIn('name="amount" value="3" min="1" max="3"', html)
        self.assertIn(f'/parent/kid/{other["_id"]}?days=30', html)
        self.assertIn('class="card trend"', html)
        self.assertEqual(html.count('name="days"'), 1)
        self.assertLess(html.index('data-trend-panel'), html.index('name="days"'))
        self.assertIn("data-wallet-range>近 30 天<", html)
        self.assertEqual(html.count('class="dot"'), 30)
        fields = {name: re.search(fr'name="{name}" value="([^"]+)"', html)[1]
                  for name in ("_csrf", "member_scope", "idempotency_key", "next")}
        award = {**fields, "amount": "3", "reason": "阅读", "kid_id": str(child["_id"])}
        response = self.web.post("/parent/award", data=award, base_url=HOST)
        self.assertEqual(response.location, path + "?days=30")
        headers = {"X-Questly-Partial": "main-v1"}
        parent = self.web.get(path, base_url=HOST, headers=headers).json["mainHtml"]
        self.assertIn("data-wallet-earned>3<", parent)
        self.assertIn("data-wallet-net>+3<", parent)
        self.assertIn('class="green">+3</b>', parent)
        sibling = self.web.get(f"/parent/kid/{other['_id']}?days=30", base_url=HOST, headers=headers).json["mainHtml"]
        self.assertIn("data-wallet-net>+150<", sibling)
        self.assertIn('class="green">0</b>', sibling)
        self.assertEqual(sibling.count('class="dot"'), 30)
        self.post(self.web, "/switch", "/parent/")
        self.unlock(self.web, child["_id"], "4321")
        page = self.get(self.web, "/me/stuff?days=30&kid=" + str(other["_id"])).get_data(as_text=True)
        self.assertIn("data-wallet-net>+28<", page)
        self.assertIn("最近流水", page)
        self.assertIn("data-wallet-range>近 30 天<", page)
        self.assertNotIn("今日任务进度", page)
        self.assertIn('class="card trend"', page)
        self.assertEqual(page.count('name="days"'), 1)
        self.assertLess(page.index('data-trend-panel'), page.index('name="days"'))
        self.assertEqual(page.count('class="dot"'), 30)
        self.assertIn('class="green">+3</b>', page)
        for route in ("/me/", "/me/stuff"):
            for days, net in ((7, 3), (30, 28)):
                result = self.web.get(f"{route}?days={days}&kid={other['_id']}", base_url=HOST,
                                      headers={"X-Questly-Partial": "wallet-v1"}).json
                self.assertEqual((result["kid"], result["net"]), (str(child["_id"]), net))
                self.assertIn('class="green">+3</b>', result["trend"])
                self.assertEqual(result["trend"].count('class="dot"'), days)
                self.assertEqual(result["trend"].count('name="days"'), 1)
        self.assertNotIn("初始积分", self.get(self.web, "/me/").get_data(as_text=True))
        with self.app.app_context():
            registry().families.update_one({"_id": owner["family_id"]}, {"$set": {"analysis_policy": "free"}})
        partial = self.web.get("/me/stuff?days=30", base_url=HOST, headers=headers).json["mainHtml"]
        self.assertIn("data-wallet-earned>3<", partial)
        self.assertIn("data-wallet-net>+28<", partial)
        self.assertEqual(partial.count('name="days"'), 1)
        self.assertIn('class="card trend"', partial)
        self.assertIn("期初积分", partial)

    def test_two_sessions_share_task_approval_and_the_actual_pet_effect(self):
        self.onboard(self.web, "two-session")
        family = self.create_family(self.web, "two-session", "验收家庭")
        self.unlock(self.web, family["user_id"], "904321")
        self.post(self.web, "/parent/family/kids", "/parent/family", name="小甲", pin="4321")
        with self.app.app_context():
            db = family_db(family["family_id"])
            kid = db.users.find_one({"role": "kid"})
            db.users.update_one({"_id": kid["_id"]}, {"$set": {"points": 80}})
            db.pets.update_one({"kid_id": kid["_id"]}, {"$set": {"hp": 95}})
            quest = db.quests.insert_one({
                "title": "阅读", "active": True, "repeat": "daily", "points": 10,
            }).inserted_id
        child = self.app.test_client()
        self.post(child, "/login", "/login", identity="two-session", password=PASSWORD)
        self.unlock(child, kid["_id"], "4321")
        self.post(child, f"/me/quests/{quest}/done", "/me/", idempotency_key="task")
        with self.app.app_context():
            claim = db.quest_claims.find_one({"quest_id": quest})
            self.assertEqual(db.users.find_one(kid["_id"])["points"], 80)

        for _ in range(2):
            self.post(self.web, f"/parent/approvals/quest/{claim['_id']}",
                      "/parent/approvals", decision="approve")

        with self.app.app_context():
            self.assertEqual(db.users.find_one(kid["_id"])["points"], 90)
            self.assertEqual(db.pets.find_one({"kid_id": kid["_id"]})["hp"], 100)
            self.assertEqual(db.transactions.count_documents({"source_id": claim["_id"]}), 1)
            entry = db.transactions.find_one({"source_id": claim["_id"]})
        receipt = self.get(child, "/me/").get_data(as_text=True)
        self.assertIn(str(entry["_id"]), receipt)
        self.assertIn("生命值变化 +5", receipt)

    def native_ticket(self, client, union_id, quick=False, **contacts):
        verifier = "verified_quick_identity" if quick else "verified_identity"
        body = {"code": "native", **({"flow": "quick"} if quick else {})}
        with patch(f"app.views.cloud.huawei.{verifier}", return_value=HuaweiIdentity(union_id, **contacts)) as verify:
            result = client.post("/auth/huawei/app/exchange", json=body, base_url=HOST)
        verify.assert_called_once_with("native", *(() if quick else ("APP",)))
        self.assertEqual(result.status_code, 200)
        return result.json["ticket"]

    def test_account_login_aliases_native_onboarding_and_logout_revokes_session(self):
        ticket = self.native_ticket(self.web, "native-user", quick=True, phone="+8613800138000")
        handoff = "__Host-questly-handoff"
        self.web.set_cookie(handoff, ticket, domain="questly.test", secure=True)
        self.assertEqual(self.get(self.web, "/auth/huawei/app/complete").location, "/account/setup")
        self.assertIsNone(self.web.get_cookie(handoff, domain="questly.test"))
        other = self.app.test_client()
        other.set_cookie(handoff, ticket, domain="questly.test", secure=True)
        self.assertEqual(self.get(other, "/auth/huawei/app/complete").location, "/login")
        self.assertIn('value="+8613800138000"', self.get(self.web, "/account/setup").get_data(as_text=True))
        result = self.post(self.web, "/account/setup", "/account/setup", username="Native-user",
                           password=PASSWORD, confirm_password=PASSWORD, email="Family@example.test", phone="13800138000")
        self.assertEqual(result.location, "/who")
        self.post(self.web, "/parent/account", "/parent/account", action="username", username="Native-user")
        member = self.create_family(self.web, "native-user", "家庭甲")
        for identity in ("NATIVE-USER", "family@example.test", "13800138000", "+86 13800138000"):
            client = self.app.test_client()
            result = self.post(client, "/login", "/login", identity=identity, password=PASSWORD)
            self.assertEqual(result.location, "/who", identity)
            self.assertIn("家庭甲家长", self.get(client, "/who").get_data(as_text=True))
            self.assertEqual(self.get(client, "/parent/").location, "/")
        self.unlock(self.web, member["user_id"], "904321")
        overview = self.get(self.web, "/parent/account").get_data(as_text=True)
        self.assertIn("fa***@example.test", overview)
        self.assertNotIn("family@example.test", overview)
        self.assertIn("native-user", self.get(self.web, "/parent/account?view=profile").get_data(as_text=True))
        old_cookie = self.web.get_cookie("session", domain="questly.test")
        self.assertEqual(self.post(self.web, "/logout", "/parent/family").location, "/login")
        other.set_cookie("session", old_cookie.value, domain="questly.test", secure=True)
        self.assertEqual(self.get(other, "/parent/").location, "/")
        self.assertEqual(self.get(other, "/").location, "/login")
        self.assertEqual(self.huawei(self.web, "native-user").location, "/who")
        self.assertIn("家庭甲家长", self.get(self.web, "/who").get_data(as_text=True))
        self.post(self.web, "/logout", "/who")
        self.web.set_cookie(handoff, self.native_ticket(self.web, "native-user", quick=True),
                            domain="questly.test", secure=True)
        self.assertEqual(self.get(self.web, "/auth/huawei/app/complete").location, "/who")

    def test_pins_isolate_family_roles_and_owner_manages_members(self):
        self.onboard(self.web, "owner-a")
        other = self.app.test_client()
        self.onboard(other, "owner-b")
        first = self.create_family(self.web, "owner-a", "家庭甲")
        second = self.create_family(other, "owner-b", "家庭乙")
        with self.web.session_transaction(base_url=HOST) as state:
            session_id = token_key(state["account_session"])
        with self.app.app_context():
            root = registry()
            root.memberships.insert_one({
                "account_id": first["account_id"], "family_id": second["family_id"],
                "role": "parent", "user_id": ObjectId(),
            })
            root.account_sessions.update_one({"_id": session_id}, {"$set": {
                "family_id": second["family_id"], "uid": second["user_id"], "auth_version": 0,
            }})
        who = self.get(self.web, "/who").get_data(as_text=True)
        self.assertIn("家庭甲家长", who)
        self.assertNotIn("家庭乙", who)
        self.assertNotIn("切换家庭", who)
        self.assertEqual(self.get(self.web, "/parent/").location, "/")
        self.assertTrue(self.unlock(self.web, first["user_id"], "0000").location.startswith("/hi/"))
        self.assertEqual(self.unlock(self.web, first["user_id"], "904321").location, "/parent/")
        for path in ("/parent/", "/parent/quests", "/parent/rewards", "/parent/approvals", "/parent/settings"):
            self.assertEqual(self.get(self.web, path).status_code, 200, path)
        self.post(self.web, "/parent/family/kids", "/parent/family", name="小甲", pin="4321")
        self.assertEqual(self.post(self.web, "/parent/family/parents", "/parent/family",
                                   name="家长甲", pin="3456").status_code, 404)
        with self.app.app_context():
            db = family_db(first["family_id"])
            child = db.users.find_one({"role": "kid"})
            parent = {"_id": ObjectId(), "role": "parent", "managed_parent": True,
                      "name": "家长甲", "status": "active", **pin_fields("3456")}
            db.users.insert_one(parent)
        self.assertNotEqual(first["family_id"], second["family_id"])
        self.assertEqual(self.post(other, f"/families/{first['family_id']}/select", "/who").status_code, 404)
        self.assertEqual(self.get(other, f"/hi/{child['_id']}").status_code, 404)
        self.post(self.web, "/switch", "/parent/family")
        self.assertEqual(self.get(self.web, "/parent/").location, "/")
        self.assertIn("小甲", self.get(self.web, "/who").get_data(as_text=True))
        self.assertEqual(self.unlock(self.web, child["_id"], "4321").location, "/me/")
        self.assertEqual(self.get(self.web, "/parent/").location, "/me/")
        self.assertEqual(self.get(self.web, "/parent/account").location, "/me/")
        self.assertEqual(self.post(self.web, "/parent/account", "/me/",
                                   action="username", username="越权").status_code, 403)
        self.post(self.web, "/switch", "/me/")
        self.assertEqual(self.unlock(self.web, parent["_id"], "3456").location, "/parent/")
        self.assertNotIn('name="username"', self.get(self.web, "/parent/account").get_data(as_text=True))
        self.assertNotIn('id="family-invitations"', self.get(self.web, "/parent/family").get_data(as_text=True))
        self.assertEqual(self.post(self.web, "/parent/family", "/parent/family", action="invite").status_code, 403)
        self.assertEqual(self.post(self.web, f"/parent/family/kids/{child['_id']}", "/parent/family",
                                   action="deactivate").status_code, 403)
        self.assertEqual(self.post(self.web, "/parent/account", "/parent/account",
                                   action="username", username="越权").status_code, 403)
        self.post(self.web, "/switch", "/parent/family")
        self.unlock(self.web, first["user_id"], "904321")
        update = f"/parent/family/parents/{parent['_id']}"
        self.assertIn("重置「家长甲」的 PIN", self.get(self.web, "/parent/account?view=pin").get_data(as_text=True))
        self.post(self.web, update, "/parent/account", action="pin", pin="54321")
        self.post(self.web, "/switch", "/parent/family")
        self.assertTrue(self.unlock(self.web, parent["_id"], "3456").location.startswith("/hi/"))
        self.assertEqual(self.unlock(self.web, parent["_id"], "54321").location, "/parent/")
        self.post(self.web, "/switch", "/parent/family")
        self.unlock(self.web, first["user_id"], "904321")
        self.post(self.web, update, "/parent/family", action="remove")
        self.post(self.web, "/switch", "/parent/family")
        self.assertEqual(self.get(self.web, f"/hi/{parent['_id']}").status_code, 404)

    def test_identity_picker_and_pin_follow_the_signed_in_account(self):
        self.onboard(self.web, "profile-choice")
        page = self.get(self.web, "/who").get_data(as_text=True)
        self.assertIn('action="/who/family"', page)
        self.assertIn('action="/who/join"', page)
        self.assertNotIn('href="/hi/', page)
        owner = self.create_family(self.web, "profile-choice", "小家 & Friends")
        path = f"/hi/{owner['user_id']}"
        page = self.get(self.web, "/who").get_data(as_text=True)
        self.assertIn("小家 &amp; Friends", page)
        self.assertIn('href="' + path + '"', page)
        self.assertNotIn('action="/who/family"', page)
        self.assertNotIn('action="/who/join"', page)
        self.assertIn('action="/logout"', page)
        pin = self.get(self.web, path).get_data(as_text=True)
        self.assertIn('href="/who"', pin)
        self.assertIn('id="pin-dots"', pin)
        self.assertNotIn("904321", pin)
        self.assertEqual(self.unlock(self.web, owner["user_id"], "904321").location, "/parent/")
        self.assertEqual(self.post(self.web, "/logout", "/who").location, "/login")
        self.assertEqual(self.get(self.web, "/who").location, "/login")

    def test_family_inactive_child_stays_manageable_but_old_sessions_stay_locked(self):
        self.onboard(self.web, "kids-owner")
        owner = self.create_family(self.web, "kids-owner", "测试家庭")
        self.unlock(self.web, owner["user_id"], "904321")
        page = "/parent/family"
        self.post(self.web, page + "/kids", page, name="小宇", pin="4321", points="25")
        with self.app.app_context():
            db = family_db(owner["family_id"])
            kid = db.users.find_one({"role": "kid"})
            uid = kid["_id"]
            db.pets.update_one({"kid_id": uid}, {"$set": {"hp": 0, "name": "奶糖"}})
        update = f"{page}/kids/{uid}"
        other = self.app.test_client()
        self.huawei(other, "kids-owner")
        self.assertEqual(self.unlock(other, uid, "4321").location, "/me/")
        self.assertEqual(self.post(other, update, "/me/", action="deactivate").location, "/me/")
        self.app.config.update(MODERN_UI_FAMILIES={str(owner["family_id"])}, PARTIAL_NAVIGATION="all")
        html = self.get(self.web, page).get_data(as_text=True)
        self.assertIn("可用积分 25 · 奶糖的生命值 0", html)
        self.assertIn('value="deactivate"', html)
        self.assertIn(f'/parent/?kid={uid}', html)
        self.assertNotIn('name="current_pin"', html)
        self.assertNotIn("家庭信息", html)
        self.assertEqual(self.post(self.web, update, page, action="deactivate").location, page)
        fragment = self.web.get(page, base_url=HOST, headers={"X-Questly-Partial": "main-v1"}).json["mainHtml"]
        self.assertIn("小宇（已停用）", fragment)
        self.assertIn('class="flash flash--info" role="status"', fragment)
        self.assertIn("积分及历史记录已保留", fragment)
        self.assertNotIn('class="notice-stack"', fragment)
        self.assertIn('class="notice-stack"', html.split("</main>", 1)[1])
        self.assertEqual(self.post(self.web, update, page, action="deactivate").location, page)
        self.assertNotIn("积分及历史记录已保留", self.get(self.web, page).get_data(as_text=True))
        self.assertIn('value="restore"', fragment)
        self.assertNotIn(f'/parent/?kid={uid}', fragment)
        self.assertNotIn('value="deactivate"', fragment)
        self.assertNotIn("小宇", self.get(self.web, "/parent/").get_data(as_text=True))
        self.assertEqual(self.get(self.web, f"/parent/kid/{uid}").location, "/parent/")
        self.assertEqual(self.get(self.web, f"/parent/kid/{uid}/pet").location, page)
        self.assertNotEqual(self.get(other, "/me/").status_code, 200)
        self.assertNotIn("小宇", self.get(other, "/who").get_data(as_text=True))
        self.assertEqual(self.get(other, f"/hi/{uid}").status_code, 404)
        self.app.config["MODERN_UI_FAMILIES"] = set()
        classic = self.get(self.web, page).get_data(as_text=True)
        self.assertIn("小宇（已停用）", classic)
        self.assertIn('value="restore"', classic)
        self.post(self.web, update, page, action="save", name="小宇同学")
        for _ in range(2):
            self.assertEqual(self.post(self.web, update, page, action="restore").location, page)
        self.assertNotEqual(self.get(other, "/me/").status_code, 200)
        self.assertEqual(self.unlock(other, uid, "4321").location, "/me/")
        with self.app.app_context():
            restored = db.users.find_one({"_id": uid})
            self.assertEqual((restored["name"], restored["status"], restored["points"]), ("小宇同学", "active", 25))
            self.assertEqual(restored["pin_hash"], kid["pin_hash"])
            self.assertEqual(restored["auth_version"], kid.get("auth_version", 0) + 2)
            self.assertEqual(db.pets.find_one({"kid_id": uid})["hp"], 0)
            for action in ("kid.deactivated", "kid.restored"):
                self.assertEqual(db.audit_logs.count_documents({"action": action, "target_id": str(uid)}), 1)

    def test_family_invitations_inline_and_parent_pin_on_account_only(self):
        self.onboard(self.web, "invite-owner")
        owner = self.create_family(self.web, "invite-owner", "邀请家庭")
        uid = owner["user_id"]
        self.unlock(self.web, uid, "904321")
        self.app.config["MODERN_UI_FAMILIES"] = {str(owner["family_id"])}
        page = "/parent/family"
        account = "/parent/account"
        update = f"{page}/parents/{uid}"
        self.assertEqual(self.get(self.web, "/family/invitations").status_code, 404)
        html = self.get(self.web, page).get_data(as_text=True)
        self.assertLess(html.index('id="family-invitations"'), html.index('class="card family-parents"'))
        self.assertIn('action="/family/leave"', html)
        self.assertNotIn('name="current_pin"', html)
        self.assertNotIn('href="/parent/account#parent-pin"', self.get(self.web, "/parent/settings").get_data(as_text=True))
        profile = self.get(self.web, account + "?view=pin").get_data(as_text=True).split('id="account-info"')[1].split("</section>")[0]
        self.assertIn('id="parent-pin"', profile)
        self.assertIn('name="current_pin"', profile)
        self.assertIn(f'action="{update}"', profile)
        issued = self.post(self.web, page, page, action="invite")
        self.assertEqual(issued.cache_control.no_store, True)
        self.assertIn("data-copy-invite", issued.get_data(as_text=True))
        code = re.search(r'<code>([^<]+)</code>', issued.get_data(as_text=True))[1]
        pending = self.get(self.web, page).get_data(as_text=True)
        self.assertNotIn(code, pending)
        revoke = f"{page}/invites/{token_key(code)}/revoke"
        self.assertIn(revoke, pending)
        self.assertEqual(self.post(self.web, revoke, page).location, page + "#family-invitations")
        self.assertNotIn(revoke, self.get(self.web, page).get_data(as_text=True))
        with self.app.app_context():
            self.assertEqual(registry().family_invitations.find_one({"_id": token_key(code)})["status"], "revoked")
        self.assertEqual(self.post(self.web, "/family/leave", page).status_code, 403)
        wrong = self.post(self.web, update, account, action="pin", current_pin="1111", pin="7654")
        self.assertEqual(wrong.location, account + "?view=pin#parent-pin")
        valid = self.post(self.web, update, account, action="pin", current_pin="904321", pin="7654")
        self.assertEqual(valid.location, "/who")
        self.assertEqual(self.unlock(self.web, uid, "7654").location, "/parent/")

    def test_classic_parent_navigation_scope_and_full_page_fallback(self):
        self.app.config.update(PARTIAL_NAVIGATION="all", MODERN_UI_FAMILIES=set())
        headers = {"X-Questly-Partial": "main-v1"}
        path = "/parent/quests"
        anonymous = self.app.test_client().get(path, base_url=HOST, headers=headers)
        self.assertEqual((anonymous.status_code, anonymous.json["location"]), (401, "/"))

        self.onboard(self.web, "navigation-owner")
        owner = self.create_family(self.web, "navigation-owner", "试点家庭")
        self.unlock(self.web, owner["user_id"], "904321")
        scope = None
        for route, endpoint, heading in (("/parent/", "dashboard", "奖励积分"),
                                          (path, "quests", "任务管理"),
                                          ("/parent/rewards", "rewards", "奖励商城")):
            full = self.get(self.web, route)
            html = full.get_data(as_text=True)
            self.assertIn("data-partial-scope", html)
            partial = self.web.get(route, base_url=HOST, headers=headers)
            self.assertEqual(partial.status_code, 200)
            self.assertEqual(partial.headers["Cache-Control"], "no-store")
            self.assertIn("X-Questly-Partial", partial.vary)
            payload = partial.json
            self.assertEqual(payload["nav"]["page"], f"parent.{endpoint}")
            self.assertEqual(payload["title"], f"{heading} · 试点家庭")
            self.assertIn(f"<h2>{heading}</h2>", payload["mainHtml"])
            self.assertNotIn('class="topbar"', payload["mainHtml"])
            scope = scope or payload["scope"]
            self.assertEqual(payload["scope"], scope)

        self.app.config["PARTIAL_NAVIGATION"] = "harmony"
        without_pilot = self.web.get(path, base_url=HOST, headers=headers)
        self.assertFalse(without_pilot.is_json)
        self.assertNotIn("data-partial-scope", without_pilot.get_data(as_text=True))
        native = self.web.get(path, base_url=HOST, headers={**headers, "User-Agent": "QuestlyHarmony QuestlyHuaweiEmbed"})
        self.assertEqual(native.json["scope"], scope)
        for route, endpoint in (("/parent/family", "parent.family"), ("/parent/settings", "parent.settings")):
            web = self.web.get(route, base_url=HOST, headers=headers)
            self.assertFalse(web.is_json)
            self.assertNotIn("data-partial-scope", web.get_data(as_text=True))
            native = self.web.get(route, base_url=HOST, headers={
                **headers, "User-Agent": "QuestlyHarmony QuestlyHuaweiEmbed",
            })
            self.assertEqual(native.json["scope"], scope)
            self.assertEqual(native.json["nav"]["page"], endpoint)
            self.assertIn("X-Questly-Partial", native.vary)
            self.assertEqual(native.headers["Cache-Control"], "no-store")
        self.assertIn("settings-about.js", web.get_data(as_text=True))
        self.app.config["PARTIAL_NAVIGATION"] = "all"

        self.post(self.web, "/parent/family/kids", "/parent/family", name="小甲", pin="4321")
        with self.app.app_context():
            child = family_db(owner["family_id"]).users.find_one({"role": "kid"})
        self.post(self.web, "/switch", "/parent/family")
        self.unlock(self.web, child["_id"], "4321")
        for route in (path, "/parent/family", "/parent/settings"):
            forbidden = self.web.get(route, base_url=HOST, headers=headers)
            self.assertEqual((forbidden.status_code, forbidden.json["location"]), (403, "/me/"))
            self.assertNotIn("mainHtml", forbidden.json)

    def test_news_cursor_reads_only_delivered_items_and_scopes_mark_all(self):
        self.app.config.update(PARTIAL_NAVIGATION="all", MODERN_UI_FAMILIES=None)
        self.onboard(self.web, "paged-inbox")
        owner = self.create_family(self.web, "paged-inbox", "测试家庭")
        uid = owner["user_id"]
        self.unlock(self.web, uid, "904321")
        path = "/parent/news"
        stamp = now()
        with self.app.app_context():
            db = family_db(owner["family_id"])
            def insert(user_id, number):
                return db.notifications.insert_one({
                    "user_id": user_id, "event": "approval_waiting", "title": f"消息-{number}号",
                    "body": "", "read": False, "created_at": stamp,
                }).inserted_id

            # All records share the same time, forcing the secondary sort key to break ties.
            ids = [insert(uid, i) for i in range(55)]
            foreign = insert(ObjectId(), 99)
            def remaining():
                return db.notifications.count_documents({"user_id": uid, "read": False})

            self.assertEqual(self.web.head(path, base_url=HOST).status_code, 200)
            self.assertEqual(self.web.get(path, base_url=HOST, headers={"Sec-Purpose": "prefetch"}).status_code, 200)
            self.assertEqual(self.get(self.web, f"{path}?before={foreign}").status_code, 404)
            self.assertEqual(self.get(self.web, path + "?before=broken").status_code, 400)
            self.assertEqual(remaining(), 55)
            headers = {"X-Questly-Partial": "main-v1"}
            page = self.web.get(path, base_url=HOST, headers=headers).json
            self.assertEqual(page["nav"]["unread"], 5)
            self.assertEqual(remaining(), 5)
            html = page["mainHtml"]
            self.assertEqual(html.count("news-unread"), 50)
            self.assertIn(f"before={ids[5]}", html)
            self.assertNotIn("消息-4号", html)
            insert(uid, 55)
            page = self.web.get(f"{path}?before={ids[5]}", base_url=HOST, headers=headers).json
            self.assertEqual(page["mainHtml"].count("news-unread"), 5)
            self.assertIn(f"after={ids[4]}", page["mainHtml"])
            self.assertEqual(page["nav"]["unread"], 1)
            self.assertEqual(remaining(), 1)
            self.assertIn("消息-54号", self.get(self.web, f"{path}?after={ids[4]}").get_data(as_text=True))
            self.assertEqual(remaining(), 1)
            csrf = re.search(r'name="_csrf" value="([^"]+)"', html)[1]
            scope = re.search(r'name="mark_all" value="([^"]+)"', html)[1]
            data = {"_csrf": csrf, "mark_all": "another-session"}
            self.assertEqual(self.web.post(path, base_url=HOST, data=data).status_code, 400)
            self.assertEqual(remaining(), 1)
            data["mark_all"] = scope
            self.assertEqual(self.web.post(path, base_url=HOST, data=data).status_code, 302)
            self.assertEqual(remaining(), 0)
            self.assertFalse(db.notifications.find_one(foreign)["read"])

    def test_parent_news_localizes_known_events_without_rewriting_history(self):
        self.app.config.update(PARTIAL_NAVIGATION="all", MODERN_UI_FAMILIES=None)
        self.onboard(self.web, "news-owner")
        owner = self.create_family(self.web, "news-owner", "测试家庭")
        self.unlock(self.web, owner["user_id"], "904321")
        path = "/parent/news"
        self.assertIn("还没有新消息", self.get(self.web, path).get_data(as_text=True))
        with self.app.app_context():
            db = family_db(owner["family_id"])
            def add(title, body):
                return db.notifications.insert_one({
                    "user_id": owner["user_id"], "event": "approval_waiting", "title": title,
                    "body": body, "created_at": now(), "read": False,
                }).inserted_id

            old_title = "🏆 哥哥 finished 跳绳 PB"
            old_body = ("Quest: 跳绳 PB (daily)\nWorth 5 points\n"
                        "哥哥 has 16 points right now\nApprove it in Questly to pay out.")
            legacy = add(old_title, old_body)
            add("爸爸 代 弟弟 提交了读书", "任务奖励：3 积分\n请在 Questly 中审核任务申请。")
            add("🍩 哥哥 兑换了 甜甜圈", "花费：4 积分\n哥哥 还剩 12 积分\n自选 <口味>\n"
                "请交付奖励，然后在 Questly 中标记为已交付。")
            add("Custom finished title", "Worth 3 points\nKeep <this>")
        page = self.web.get(path, base_url=HOST, headers={"X-Questly-Partial": "main-v1"}).json
        self.assertEqual(page["nav"]["unread"], 0)
        html = page["mainHtml"]
        self.assertEqual(html.count("news-unread"), 4)
        for text in ('class="card news-list"', "哥哥 提交了「跳绳 PB」", "每天 · 任务奖励 5 积分",
                     "提交时余额 16 积分", "爸爸 代 弟弟 提交了「读书」", "兑换后余额 12 积分",
                     "自选 &lt;口味&gt;", "Custom finished title", "Keep &lt;this&gt;"):
            self.assertIn(text, html)
        self.assertNotIn("Approve it in Questly", html)
        self.web.set_cookie("questly_locale", "en", domain="questly.test")
        english = self.get(self.web, path).get_data(as_text=True)
        self.assertNotIn("news-unread", english)
        for text in ("Daily · Task points: 5", "爸爸 submitted “读书” for 弟弟", "哥哥 redeemed “甜甜圈”",
                     "Points spent: 4", "自选 &lt;口味&gt;"):
            self.assertIn(text, english)
        with self.app.app_context():
            saved = db.notifications.find_one(legacy)
            self.assertTrue(saved["read"])
            self.assertEqual((saved["title"], saved["body"]), (old_title, old_body))

    def test_child_period_refresh_without_page_navigation_and_news(self):
        self.app.config.update(KID_PARTIAL_NAVIGATION="off", MODERN_UI_FAMILIES=None)
        self.onboard(self.web, "period-owner")
        owner = self.create_family(self.web, "period-owner", "测试家庭")
        self.unlock(self.web, owner["user_id"], "904321")
        self.post(self.web, "/parent/family/kids", "/parent/family", name="小甲", pin="4321", points="8")
        with self.app.app_context():
            db = family_db(owner["family_id"])
            kid = db.users.find_one({"role": "kid"})["_id"]
            registry().families.update_one({"_id": owner["family_id"]}, {"$set": {"analysis_policy": "free"}})
            item = {"user_id": kid, "event": "shop_new", "title": "📚 New in the shop: 图书",
                    "body": "Costs 5 points\n自选一本\nAvailable: 每月 1 件", "created_at": now(), "read": False}
            db.notifications.insert_one(item)
        self.post(self.web, "/switch", "/parent/")
        self.unlock(self.web, kid, "4321")
        for path in ("/me/", "/me/stuff"):
            html = self.get(self.web, path).get_data(as_text=True)
            self.assertNotIn("data-partial-scope", html)
            scope = re.search(r'data-period-scope="([^"]+)"', html)[1]
            self.assertIn("data-wallet-period", html)
            for days in [30, 7]:
                period = self.web.get(f"{path}?days={days}", base_url=HOST,
                                      headers={"X-Questly-Partial": "wallet-v1"}).json
                self.assertEqual((period["kid"], period["days"], period["scope"]), (str(kid), days, scope))
                self.assertEqual(period["trend"].count('class="dot"'), days)
                self.assertNotIn("mainHtml", period)
        page = self.get(self.web, "/me/news").get_data(as_text=True)
        for text in ("奖励上新：图书", "兑换需要 5 积分", "自选一本", "可兑换数量：每月 1 件", "news-unread"):
            self.assertIn(text, page)
        self.assertNotIn("New in the shop", page)
        self.assertNotIn("news-unread", self.get(self.web, "/me/news").get_data(as_text=True))
        with self.app.app_context():
            saved = db.notifications.find_one(item["_id"])
            self.assertTrue(saved["read"])
            self.assertEqual(saved["title"], item["title"])

    def test_child_tasks_screen_keeps_steps_and_requests_in_scope(self):
        self.app.config.update(KID_PARTIAL_NAVIGATION="all", PARTIAL_FORMS=True)
        self.onboard(self.web, "child-task-screen")
        owner = self.create_family(self.web, "child-task-screen", "任务页家庭")
        self.app.config["MODERN_UI_FAMILIES"] = {str(owner["family_id"])}
        self.unlock(self.web, owner["user_id"], "904321")
        self.post(self.web, "/parent/family/kids", "/parent/family", name="任务小甲", pin="4321")
        self.post(self.web, "/parent/family/kids", "/parent/family", name="任务小乙", pin="4322")
        with self.app.app_context():
            db = family_db(owner["family_id"])
            kid = db.users.find_one({"name": "任务小甲"})
            sibling = db.users.find_one({"name": "任务小乙"})
            task = db.quests.insert_one({
                "title": "每天阅读", "active": True, "repeat": "daily", "points": 10,
                "assigned_to": [kid["_id"]], "subtasks": [{"id": "read", "text": "阅读一章"}],
            }).inserted_id
            db.quests.insert_one({"title": "每周整理", "active": True, "repeat": "weekly",
                                  "points": 5, "times_per_period": 2})
            db.quests.insert_one({"title": "仅小乙可见", "active": True, "points": 3,
                                  "assigned_to": [sibling["_id"]]})

        headers = {"X-Questly-Partial": "main-v1", "User-Agent": "QuestlyHarmony"}
        self.assertEqual(self.web.get("/me/tasks", base_url=HOST, headers=headers).status_code, 403)
        child = self.app.test_client()
        self.post(child, "/login", "/login", identity="child-task-screen", password=PASSWORD)
        self.unlock(child, kid["_id"], "4321")
        path = "/me/tasks"

        def page():
            reply = child.get(f"{path}?kid_id={sibling['_id']}", base_url=HOST, headers=headers)
            self.assertEqual(reply.status_code, 200)
            return reply.json

        first = page()
        self.assertEqual(first["nav"]["page"], "kid.tasks")
        self.assertEqual(first["nav"]["previewKey"], "tasks")
        markup = first["mainHtml"]
        for text in ("本期任务", "每天阅读", "每天一次", "每周 2 次", "还差 1 项步骤"):
            self.assertIn(text, markup)
        self.assertNotIn("仅小乙可见", markup)
        self.assertNotIn("tasks-identity", markup)
        full = self.get(child, path).get_data(as_text=True)
        self.assertIn('aria-controls="preview-role"', full)
        self.assertRegex(full, r'data-preview-key="tasks"\s+aria-current="page"')
        csrf = re.search(r'name="_csrf" value="([^"]+)"', full)[1]

        def submit(action, **data):
            return child.post(action, base_url=HOST, data={"_csrf": csrf, "return_to": "tasks", **data},
                              headers={"X-Questly-Partial": "form-v1", "X-Questly-Scope": first["scope"]})

        done = f"/me/quests/{task}/done"
        step = f"/me/quests/{task}/step/read"
        self.assertEqual(submit(done, idempotency_key="child-task-screen").status_code, 422)
        for _ in range(2):
            self.assertEqual(submit(step, complete="1").status_code, 200)
        complete = page()["mainHtml"]
        self.assertIn('aria-pressed="true"', complete)
        self.assertIn(f'form="quest-claim-{task}"', complete)
        self.assertIn('name="submit_note"', complete)
        self.assertEqual(submit(done, idempotency_key="child-task-screen", submit_note="字" * 241).status_code, 422)
        submission_note = "阅读了第一章 <记录>"
        for note in ("  " + submission_note + "\r\n补充说明  ", submission_note + "\n补充说明"):
            result = submit(done, idempotency_key="child-task-screen", submit_note=note)
            self.assertEqual((result.status_code, result.json["location"]), (200, path))
        self.assertEqual(submit(done, idempotency_key="child-task-screen", submit_note="修改后的说明").status_code, 422)
        pending = page()
        self.assertIn("待审核", pending["mainHtml"])
        self.assertEqual(pending["nav"]["points"], 0)
        with self.app.app_context():
            self.assertEqual(db.quest_claims.count_documents({"quest_id": task}), 1)
            claim = db.quest_claims.find_one({"quest_id": task})
            self.assertEqual(claim["submit_note"], submission_note + "\n补充说明")
            self.assertEqual(claim["submitted_steps"], ["阅读一章"])
            db.quests.update_one({"_id": task}, {"$set": {"subtasks": [{"id": "new", "text": "改版后的步骤"}]}})
        parent_page = "/parent/approvals?show=all"
        pending_html = self.get(self.web, parent_page).get_data(as_text=True)
        self.assertIn('class="review-note">申请说明 · 阅读了第一章 &lt;记录&gt;', pending_html)
        self.assertIn(f'aria-label="通过并发分 · {kid["name"]} · 每天阅读"', pending_html)
        with self.app.app_context():
            notice = db.notifications.find_one({"claim_id": claim["_id"], "event": "approval_waiting"})
        detail = f"/parent/news?notice={notice['_id']}"
        self.assertIn(f"notice={notice['_id']}", self.get(self.web, "/parent/news").get_data(as_text=True))
        self.assertIn("阅读了第一章 &lt;记录&gt;", self.get(self.web, detail).get_data(as_text=True))
        self.assertEqual(404, self.get(child, f"/me/news?notice={notice['_id']}").status_code)
        self.assertIn("阅读一章", pending_html)
        self.assertNotIn("改版后的步骤", pending_html)
        approval_url = f"/parent/approvals/quest/{claim['_id']}"
        self.post(self.web, approval_url, parent_page, decision="approve", review_note="字" * 241)
        with self.app.app_context():
            self.assertEqual(db.quest_claims.find_one({"_id": claim["_id"]})["status"], "pending")
        self.post(self.web, approval_url, parent_page, decision="approve", review_note="  继续加油  ")
        self.post(self.web, approval_url, parent_page, decision="reject", review_note="重复操作")
        approved = page()
        self.assertIn('class="tag good">已完成', approved["mainHtml"])
        self.assertEqual(approved["nav"]["points"], 10)
        with self.app.app_context():
            self.assertEqual(db.quest_claims.find_one({"_id": claim["_id"]})["review_note"], "继续加油")
            self.assertEqual(db.transactions.count_documents({"source_id": claim["_id"]}), 1)
            weekly = db.quests.find_one({"title": "每周整理"})["_id"]
        result = self.get(self.web, detail).get_data(as_text=True)
        self.assertIn("已通过", result)
        self.assertNotIn(f'action="{approval_url}"', result)
        with self.app.app_context():
            receipt = db.notifications.find_one({"claim_id": claim["_id"], "event": "quest_approved"})
        self.assertIn("继续加油", self.get(child, f"/me/news?notice={receipt['_id']}").get_data(as_text=True))
        self.assertIn("继续加油", self.get(child, "/me/news").get_data(as_text=True))

        weekly_url = f"/me/quests/{weekly}/done"
        self.assertEqual(self.post(child, weekly_url, path, submit_note="我整理了书架").status_code, 302)
        with self.app.app_context():
            rejected = db.quest_claims.find_one({"quest_id": weekly})
        self.post(self.web, f"/parent/approvals/quest/{rejected['_id']}", parent_page,
                  decision="reject", review_note="请再整理桌面")
        self.assertIn("请再整理桌面", self.get(child, "/me/news").get_data(as_text=True))
        self.assertIn("请再整理桌面", self.get(child, "/me/stuff?tab=history&records=applications").get_data(as_text=True))
        self.assertEqual(submit(weekly_url, idempotency_key="try-again").status_code, 200)
        sibling_browser = self.app.test_client()
        self.post(sibling_browser, "/login", "/login", identity="child-task-screen", password=PASSWORD)
        self.unlock(sibling_browser, sibling["_id"], "4322")
        self.assertNotIn("请再整理桌面", self.get(sibling_browser, "/me/stuff?tab=history&records=applications").get_data(as_text=True))
        self.app.config["MODERN_UI_FAMILIES"] = set()
        classic_history = self.get(child, "/me/stuff").get_data(as_text=True)
        self.assertIn("请再整理桌面", classic_history)
        self.assertIn("我整理了书架", classic_history)
        classic = self.get(child, path)
        self.assertIn('class="tabbar"', classic.get_data(as_text=True))
        self.assertIn("每天阅读", classic.get_data(as_text=True))


    def test_goal_undo_is_single_use_and_preserves_newer_choices(self):
        from app.models import create_kid, set_kid_goal
        self.onboard(self.web, "undo-goal")
        owner = self.create_family(self.web, "undo-goal", "家庭")
        self.unlock(self.web, owner["user_id"], "904321")
        with self.app.app_context():
            db = family_db(owner["family_id"])
            kid = create_kid(db, "小甲", None, None, pin="4321", points=10)
            a, b = db.rewards.insert_many([
                {"title": title, "active": True, "cost": 50, "emoji": "🏰"} for title in ("积木", "图书")
            ]).inserted_ids
            set_kid_goal(db, kid, a)
        self.post(self.web, "/switch", "/parent/")
        self.unlock(self.web, kid, "4321")

        def clear():
            self.post(self.web, "/me/goal/clear", "/me/", goal_id=str(a))
            html = self.get(self.web, "/me/").get_data(as_text=True)
            self.assertIn("已取消为「积木」存分。", html)
            return re.search(r'name="token" value="([a-f0-9]{32})"', html)[1]

        def undo(token, expected):
            self.post(self.web, "/me/goal/undo", "/me/", token=token)
            with self.app.app_context():
                row = db.users.find_one(kid)
                self.assertEqual((row["goal_reward_id"], row["points"]), (expected, 10))

        first = clear()
        undo(first, a)
        second = clear()
        undo(first, None)
        self.post(self.web, f"/me/goal/{b}", "/me/")
        self.post(self.web, "/me/goal/clear", "/me/", goal_id=str(a))
        undo(second, b)
        self.post(self.web, f"/me/goal/{a}", "/me/")
        expired = clear()
        with self.app.app_context():
            db.users.update_one({"_id": kid}, {"$set": {"goal_undo.expires": now() - timedelta(seconds=1)}})
        undo(expired, None)
        self.post(self.web, f"/me/goal/{a}", "/me/")
        third = clear()
        with self.app.app_context():
            db.rewards.update_one({"_id": a}, {"$set": {"active": False}})
        undo(third, None)
        self.assertIn("奖励已下架，无法恢复目标。", self.get(self.web, "/me/").get_data(as_text=True))

    def test_child_dashboard_priorities_companions_and_pending_points(self):
        from app.models import create_kid, set_kid_goal
        self.onboard(self.web, "child-overview")
        owner = self.create_family(self.web, "child-overview", "家庭")
        self.unlock(self.web, owner["user_id"], "904321")
        with self.app.app_context():
            db = family_db(owner["family_id"])
            kid = create_kid(db, "小甲", None, None, pin="4321", points=20)
            goal = db.rewards.insert_one({"title": "大目标", "active": True, "cost": 50}).inserted_id
            db.rewards.insert_one({"title": "小奖励", "active": True, "cost": 5})
            set_kid_goal(db, kid, goal)
            tasks = db.quests.insert_many([
                {"title": f"任务{i}", "points": 5, "active": True, "repeat": "daily", "assigned_to": []}
                for i in range(5)
            ]).inserted_ids
        self.post(self.web, "/switch", "/parent/")
        self.unlock(self.web, kid, "4321")

        def page(path="/me/"):
            return self.get(self.web, path).get_data(as_text=True)

        home = page()
        self.assertLess(home.index("大目标"), home.index('id="today"'))
        self.assertLess(home.index('id="today"'), home.index('class="card requests"'))
        self.assertLess(home.index('class="card requests"'), home.index("data-trend-panel"))
        self.assertNotIn("还没有申请，去完成任务吧！", home)
        self.assertEqual(home.count('id="quest-claim-'), 3)
        self.assertIn("每日获得", home)
        self.post(self.web, f"/me/quests/{tasks[0]}/done", "/me/", idempotency_key="home-submit")
        home = page()
        self.assertIn("预计 +5", home.split('id="today"')[1].split("</section>")[0])
        self.assertEqual(home.count('id="quest-claim-'), 2)
        self.assertNotIn("history-head", page("/me/stuff?tab=history"))
        for species, emoji in (("cat", "🐱"), ("dog", "🐶"), ("rabbit", "🐰"), ("dinosaur", "🦖")):
            self.post(self.web, "/me/pet/customize", "/me/pet", name="小星星", species=species)
            for path in ("/me/", "/me/stuff", "/me/pet"):
                hero = page(path).split('class="hero"')[1].split('class="bar"')[0]
                self.assertIn(f'data-pet="{species}"', hero)
                self.assertIn(f'>{emoji}</span><span class="pet-label">小星星', hero)
        with self.app.app_context():
            self.assertEqual(db.users.find_one(kid)["points"], 20)
            db.family_settings.update_one({"_id": "family"}, {"$set": {"pet_rules.enabled": False}})
        self.assertNotIn("生命值 <strong>", page("/me/shop"))

    def test_classic_child_navigation_and_partial_forms(self):
        self.app.config["MODERN_UI_FAMILIES"] = set()
        self._check_child_navigation_and_partial_forms("等待家长审批", modern=False)

    def test_child_navigation_and_partial_forms(self):
        self._check_child_navigation_and_partial_forms("待交付")

    def _check_child_navigation_and_partial_forms(self, pending_label, *, modern=True):
        self.app.config.update(PARTIAL_NAVIGATION="all", KID_PARTIAL_NAVIGATION="harmony", PARTIAL_FORMS=True)
        self.onboard(self.web, "partial-form-owner")
        owner = self.create_family(self.web, "partial-form-owner", "局部提交测试")
        self.unlock(self.web, owner["user_id"], "904321")
        self.post(self.web, "/parent/family/kids", "/parent/family", name="小甲", pin="4321", points="25")
        self.post(self.web, "/parent/rewards", "/parent/rewards", title="测试奖励", cost="8",
                  stock_mode="fixed", stock="1")
        self.post(self.web, "/parent/quests", "/parent/quests", title="测试任务", points="4", times_per_period="2")
        with self.app.app_context():
            db = family_db(owner["family_id"])
            child = db.users.find_one({"role": "kid"})
            reward = db.rewards.find_one()
            quest = db.quests.find_one()
        self.post(self.web, "/switch", "/parent/")
        self.unlock(self.web, child["_id"], "4321")

        headers = {"X-Questly-Partial": "main-v1", "User-Agent": "QuestlyHarmony"}
        self.assertFalse(self.web.get("/me/", base_url=HOST, headers={"X-Questly-Partial": "main-v1"}).is_json)
        for path in ("/me/", "/me/shop", "/me/stuff", "/me/pet"):
            payload = self.web.get(path, base_url=HOST, headers=headers).json
            self.assertEqual(payload["shell"], "kid")
            self.assertEqual(payload["nav"]["points"], 25)
            self.assertNotIn('class="tabbar"', payload["mainHtml"])
        self.app.config["KID_PARTIAL_NAVIGATION"] = "all"
        scope = payload["scope"]

        def submit(action, path, scope, **data):
            page = self.get(self.web, path).get_data(as_text=True)
            csrf = re.search(r'name="_csrf" value="([^"]+)"', page)[1]
            return self.web.post(action, base_url=HOST, data={"_csrf": csrf, **data},
                headers={"X-Questly-Partial": "form-v1", "X-Questly-Scope": scope})

        buy = f"/me/shop/{reward['_id']}/buy"
        done = f"/me/quests/{quest['_id']}/done"
        self.assertEqual(submit(buy, "/me/shop", "stale-scope", idempotency_key="buy-once").status_code, 409)
        self.app.config["PARTIAL_FORMS"] = False
        self.assertEqual(submit(buy, "/me/shop", scope, idempotency_key="buy-once").status_code, 409)
        self.app.config["PARTIAL_FORMS"] = True
        expired = self.web.post(buy, base_url=HOST, headers={"X-Questly-Partial": "form-v1"})
        self.assertEqual(expired.status_code, 400)
        self.assertIn("页面已过期", expired.get_data(as_text=True))

        def request_card(path):
            html = self.get(self.web, path).get_data(as_text=True)
            return html.split('class="card requests"')[1].split("</section>")[0]

        if modern:
            self.assertIn("records=applications", request_card("/me/"))
        for _ in range(2):
            self.assertEqual(submit(done, "/me/", scope, idempotency_key="claim-once").status_code, 200)
            result = submit(buy, "/me/shop", scope, idempotency_key="buy-once")
            self.assertEqual((result.status_code, result.json["location"]), (200, "/me/shop"))
        self.assertEqual(submit(buy, "/me/shop", scope, idempotency_key="out-of-stock").status_code, 422)
        with self.app.app_context():
            self.assertEqual(db.quest_claims.count_documents({}), 1)
            self.assertEqual(db.redemptions.count_documents({}), 1)
            self.assertEqual(db.notifications.count_documents({"user_id": owner["user_id"], "event": "approval_waiting"}), 2)
            claim = db.quest_claims.find_one()
            redemption = db.redemptions.find_one()
        shop = self.web.get("/me/shop", base_url=HOST, headers=headers).json
        self.assertEqual(shop["nav"]["points"], 17)
        self.assertIn(pending_label, shop["mainHtml"])
        if modern:
            mixed = request_card("/me/")
            self.assertIn("records=applications", mixed)
            self.assertIn("records=redemptions", mixed)
            self.assertIn("任务申请 1", mixed)
            self.assertIn("奖励订单 1", mixed)

        self.post(self.web, "/switch", "/me/")
        self.unlock(self.web, owner["user_id"], "904321")
        if modern:
            from app.models import create_kid
            with self.app.app_context():
                other = create_kid(db, "小乙", None, None, pin="4321")
            other_home = request_card(f"/parent/?kid={other}")
            self.assertIn("小乙 暂无待审核申请", other_home)
            self.assertIn("全家还有 2 条，去审核", other_home)
            self.assertIn("/parent/approvals?show=all", other_home)
            self.assertNotIn("全部处理完了", other_home)
            self.assertIn("查看全家（2）", request_card(f"/parent/?kid={child['_id']}"))
        approvals = self.web.get("/parent/approvals", base_url=HOST, headers=headers).json
        self.assertEqual(approvals["nav"]["approvals"], 2)
        actions = [
            (f"/parent/approvals/quest/{claim['_id']}", "approve"),
            (f"/parent/approvals/redemption/{redemption['_id']}", "reject"),
        ]
        for action, decision in actions:
            self.assertEqual(submit(action, "/parent/approvals", approvals["scope"]).status_code, 422)
            data = {"decision": decision, "next": "/parent/approvals"}
            self.assertEqual(submit(action, "/parent/approvals", approvals["scope"], **data).status_code, 200)
            self.assertEqual(submit(action, "/parent/approvals", approvals["scope"], **data).status_code, 422)
        self.assertEqual(self.web.get("/parent/approvals", base_url=HOST, headers=headers).json["nav"]["approvals"], 0)
        if modern:
            self.assertIn("全部处理完了！", request_card(f"/parent/?kid={other}"))
        with self.app.app_context():
            self.assertEqual(db.users.find_one({"_id": child["_id"]})["points"], 29)
            self.assertEqual(db.rewards.find_one({"_id": reward["_id"]})["stock"], 1)

    def test_existing_huawei_owner_sets_first_pin_with_account_password(self):
        with self.app.app_context():
            from app.families import create_family
            account_id = registry().accounts.insert_one({"huawei_union_id": "existing-owner", "username": "existing-owner"}).inserted_id
            family_id = create_family(account_id, "原有家庭", "Asia/Shanghai", "家长", "7777")
            registry().accounts.update_one({"_id": account_id},
                                           {"$unset": {"username": "", "owned_family_id": ""}})
            member = family_db(family_id).users.find_one({"role": "parent"})
            family_db(family_id).users.update_one({"_id": member["_id"]},
                                                 {"$unset": {"pin_hash": "", "pin_length": ""}})
        self.onboard(self.web, "existing-owner")
        self.assertIn("原有家庭", self.get(self.web, "/who").get_data(as_text=True))
        self.assertTrue(self.unlock(self.web, member["_id"], "5566").location.startswith("/hi/"))
        self.assertEqual(self.unlock(self.web, member["_id"], "5566", password=PASSWORD).location, "/parent/")

    def test_account_setup_and_single_family_creation(self):
        from app.families import create_family

        self.assertEqual(self.huawei(self.web, "single-owner").location, "/account/setup")
        result = self.post(self.web, "/who/family", "/account/setup",
                           name="家庭", display_name="家长", pin="1234")
        self.assertEqual(result.status_code, 403)
        self.assertEqual(self.post(self.web, "/account/setup", "/account/setup",
                                   password=PASSWORD, confirm_password=PASSWORD, phone="13800138201",
                                   email="single-owner@example.test").location, "/who")
        self.assertIn('action="/who/family"', self.get(self.web, "/who").get_data(as_text=True))
        with self.app.app_context():
            account_id = registry().accounts.find_one({"huawei_union_id": "single-owner"})["_id"]

        def create(name):
            with self.app.app_context():
                return create_family(account_id, name, "Asia/Shanghai", "家长", "9678")

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sum(result is not None for result in pool.map(create, ("甲", "乙"))), 1)
        self.assertNotIn("创建家庭", self.get(self.web, "/who").get_data(as_text=True))
        result = self.post(self.web, "/who/family", "/who", name="重复家庭", display_name="家长", pin="1234")
        self.assertEqual(result.status_code, 409)
        with self.app.app_context():
            root = registry()
            self.assertEqual(root.memberships.count_documents({"account_id": account_id}), 1)
            self.assertEqual(root.families.count_documents({}), 1)

    def test_account_profile_and_password_use_the_system_account(self):
        self.onboard(self.web, "profile-owner")
        owner = self.create_family(self.web, "profile-owner", "家庭")
        self.unlock(self.web, owner["user_id"], "904321")
        page = "/parent/account"
        html = self.get(self.web, page).get_data(as_text=True)
        self.assertIn("账号安全", html)
        self.assertIn("第三方账号", html)
        self.assertNotIn("通知渠道", html)
        self.assertNotIn('name="username"', html)
        self.assertNotIn('id="parent-pin"', html)
        links = [html.index(f'href="{page}?view={key}"') for key in ("profile", "pin", "biometric", "password", "huawei")]
        self.assertEqual(links, sorted(links))
        profile = self.get(self.web, page + "?view=profile").get_data(as_text=True)
        self.assertIn('class="account-readonly">profile-owner</strong>', profile)
        account_info = re.search(r'<section[^>]*id="account-info"[^>]*>(.*?)</section>', profile, re.DOTALL)[1]
        self.assertIn('name="username"', account_info)
        self.assertIn("联系方式", account_info)
        self.assertNotIn("修改密码", account_info)
        self.assertEqual(self.get(self.web, "/account/identity").location, page)
        self.assertIn("登录方式", self.get(self.web, page + "?view=huawei").get_data(as_text=True))
        self.assertIn('id="parent-pin"', self.get(self.web, page + "?view=pin").get_data(as_text=True))
        self.assertIn('action="/parent/account/password"', self.get(self.web, page + "?view=password").get_data(as_text=True))
        self.assertEqual(self.get(self.web, page + "?view=face").location, page + "?view=biometric")
        self.assertIn('data-bio-devices', self.get(self.web, page + "?view=devices").get_data(as_text=True))
        self.assertEqual(self.get(self.web, page + "?view=invalid").status_code, 404)
        for path in ("/parent/signal/groups", f"/parent/channels/{owner['user_id']}"):
            self.assertEqual(self.post(self.web, path, page).status_code, 404)
        from app.models import PARENT_AVATARS
        result = self.post(self.web, "/parent/account/profile", page, name="新的称呼",
                           avatar=PARENT_AVATARS[0], username="forged-name",
                           email="Owner@example.test", phone="13900139000", password=PASSWORD)
        self.assertEqual(result.location, page)
        with self.app.app_context():
            account = registry().accounts.find_one({"_id": owner["account_id"]})
            self.assertEqual(account["username"], "profile-owner")
            self.assertEqual(account["email"], "owner@example.test")
            self.assertEqual(account["phone"], "8613900139000")
            member = family_db(owner["family_id"]).users.find_one({"_id": owner["user_id"]})
            self.assertEqual(member["name"], "新的称呼")

        other = self.app.test_client()
        self.assertEqual(self.post(other, "/login", "/login", identity="profile-owner",
                                   password=PASSWORD).location, "/who")
        new_password = "new-test-password"
        result = self.post(self.web, "/parent/account/password", page, current_password=PASSWORD,
                           new_password=new_password, confirm_password=new_password)
        self.assertEqual(result.location, "/login")
        self.assertEqual(self.get(other, "/who").location, "/login")
        self.assertEqual(self.post(self.web, "/login", "/login", identity="profile-owner",
                                   password=PASSWORD).status_code, 200)
        self.assertEqual(self.post(self.web, "/login", "/login", identity="profile-owner",
                                   password=new_password).location, "/who")

    def test_create_brand_new_demo_data(self):
        self.app.config["PUBLIC_ORIGIN"] = ""
        invoke = self.app.test_cli_runner().invoke
        result = invoke(args=["seed-demo", "--password", PASSWORD])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("already initialized", invoke(args=["seed-demo", "--password", PASSWORD]).output)
        with self.app.app_context():
            root = registry()
            self.assertEqual(root.families.count_documents({}), 2)
            for login, title in (("demo-bamboo", "阅读 15 分钟"), ("demo-stars", "整理书桌")):
                account = root.accounts.find_one({"username": login})
                member = root.memberships.find_one({"account_id": account["_id"]})
                db = family_db(member["family_id"])
                self.assertEqual(db.quests.find_one()["title"], title)
                self.assertEqual(db.users.count_documents({"role": "kid"}), 1)
                self.assertEqual(db.rewards.count_documents({}), 1)
                self.assertEqual(db.pets.count_documents({}), 1)
