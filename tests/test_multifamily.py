import os
import re
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, urlsplit
from unittest.mock import Mock, patch

from bson import ObjectId

from app import create_app
from app import huawei
from app.db import family_db, registry
from app.families import pin_fields, token_key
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
        self.assertNotIn("使用华为账号登录", embedded)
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
        if scope := re.search(r'name="_member_scope" value="([^"]+)"', html):
            data["_member_scope"] = scope[1]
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
        self.assertIn("native-user", self.get(self.web, "/parent/account").get_data(as_text=True))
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
        self.assertEqual(self.post(self.web, "/parent/account", "/parent/account",
                                   action="username", username="越权").status_code, 403)
        self.post(self.web, "/switch", "/parent/family")
        self.unlock(self.web, first["user_id"], "904321")
        update = f"/parent/family/parents/{parent['_id']}"
        self.post(self.web, update, "/parent/family", action="pin", pin="54321")
        self.post(self.web, "/switch", "/parent/family")
        self.assertTrue(self.unlock(self.web, parent["_id"], "3456").location.startswith("/hi/"))
        self.assertEqual(self.unlock(self.web, parent["_id"], "54321").location, "/parent/")
        self.post(self.web, "/switch", "/parent/family")
        self.unlock(self.web, first["user_id"], "904321")
        self.post(self.web, update, "/parent/family", action="remove")
        self.post(self.web, "/switch", "/parent/family")
        self.assertEqual(self.get(self.web, f"/hi/{parent['_id']}").status_code, 404)

    def test_family_reports_follow_real_claim_refund_and_pet_events(self):
        self.onboard(self.web, "report-owner")
        family = self.create_family(self.web, "report-owner", "积分之家")
        with self.app.app_context():
            registry().families.update_one({"_id": family["family_id"]},
                                           {"$set": {"analysis_policy": "free"}})
            db = family_db(family["family_id"])
        self.unlock(self.web, family["user_id"], "904321")
        self.post(self.web, "/parent/family/kids", "/parent/family", name="甲甲", pin="4321", points=80)
        self.post(self.web, "/parent/family/kids", "/parent/family", name="乙乙", pin="6789", points=20)
        kid = db.users.find_one({"name": "甲甲"})["_id"]
        other = db.users.find_one({"name": "乙乙"})["_id"]
        pet_page = f"/parent/kid/{kid}/pet"
        self.post(self.web, pet_page, pet_page, action="adjust", delta=-5, reason="核对上限")
        self.post(self.web, "/parent/quests", "/parent/quests", title="读故事", points=10,
                  repeat="daily", assigned_to=str(kid))
        self.post(self.web, "/parent/rewards", "/parent/rewards", title="野餐", cost=30,
                  stock_mode="periodic", stock_period="weekly", stock_scope="family", stock_limit=1)
        task = db.quests.find_one({"title": "读故事"})["_id"]
        reward = db.rewards.find_one({"title": "野餐"})["_id"]

        def check_wallet(points, hp):
            self.assertEqual(db.users.find_one({"_id": kid})["points"], points)
            self.assertEqual(db.pets.find_one({"kid_id": kid, "is_active": True})["hp"], hp)

        def switch(page, member, pin):
            self.post(self.web, "/switch", page)
            self.unlock(self.web, member, pin)

        switch("/parent/family", kid, "4321")
        self.post(self.web, f"/me/quests/{task}/done", "/me/", submit_note="读完了",
                  idempotency_key="read-once")
        check_wallet(80, 95)
        claim = db.quest_claims.find_one({"kid_id": kid})
        switch("/me/", family["user_id"], "904321")
        self.post(self.web, f"/parent/approvals/quest/{claim['_id']}", "/parent/approvals", decision="approve")
        check_wallet(90, 100)
        credit = db.transactions.find_one({"source_id": claim["_id"]})
        self.assertEqual(credit["pet_effect"]["applied_hp_delta"], 5)
        switch("/parent/family", kid, "4321")
        self.assertEqual(self.get(self.web, f"/me/history?kid_id={other}").status_code, 403)
        sibling = db.transactions.find_one({"kid_id": other})
        self.assertNotIn("乙乙", self.get(self.web, f"/me/history?record={sibling['_id']}").get_data(as_text=True))
        self.assertIn(str(credit["_id"]), self.get(self.web, "/me/history?tab=tasks").get_data(as_text=True))
        self.post(self.web, f"/me/shop/{reward}/buy", "/me/shop", expected_cost=30, idempotency_key="picnic")
        check_wallet(60, 100)
        order = db.redemptions.find_one({"kid_id": kid})
        switch("/me/", family["user_id"], "904321")
        self.post(self.web, f"/parent/approvals/redemption/{order['_id']}", "/parent/approvals", decision="reject")
        check_wallet(90, 100)
        self.assertEqual(db.stock_usage.find_one({"reward_id": reward})["used"], 0)
        for tab, phrase in (("accounts", "甲甲"), ("tasks", "读完了"), ("orders", "已退款"),
                            ("pets", "核对上限"), ("ledger", "查看事件")):
            response = self.get(self.web, f"/parent/data?tab={tab}&kid_id={kid}")
            self.assertEqual(response.status_code, 200, tab)
            self.assertIn(phrase, response.get_data(as_text=True))
        result = self.post(self.web, "/parent/history/export", "/parent/data",
                           format="json", tab="orders", kid_id=str(kid))
        self.assertEqual(result.json[0]["奖励名称"], "已隐藏")
        self.assertEqual(result.json[0]["状态"], "已退款")
        self.assertEqual(result.json[0]["原库存周期"], order["stock_reservation"]["period"])
        audit = self.get(self.web, "/parent/data?tab=audit").get_data(as_text=True)
        self.assertIn("导出数据", audit)
        self.assertNotIn("pin_hash", audit)
        self.assertEqual(db.audit_logs.find_one({"action": "kid.created", "target_id": str(kid)})["actor_id"],
                         family["user_id"])
        edit = f"/parent/family/kids/{kid}"
        self.post(self.web, edit, "/parent/family", action="delete")
        self.assertEqual(db.users.find_one({"_id": kid})["status"], "inactive")
        self.post(self.web, pet_page, pet_page, action="adjust", delta=-5, reason="停用时拒绝变更")
        check_wallet(90, 100)
        self.post(self.web, edit, "/parent/family", action="restore")
        self.assertEqual(db.users.find_one({"_id": kid})["status"], "active")
        check_wallet(90, 100)
        self.assertIn("全部账户账实相符", self.get(self.web, "/membership/analysis").get_data(as_text=True))

    def test_parent_navigation_scope_and_full_page_fallback(self):
        self.app.config["PARTIAL_NAVIGATION"] = "all"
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
        self.app.config["PARTIAL_NAVIGATION"] = "all"
        self.assertFalse(self.web.get("/parent/family", base_url=HOST, headers=headers).is_json)

        self.post(self.web, "/parent/family/kids", "/parent/family", name="小甲", pin="4321")
        with self.app.app_context():
            child = family_db(owner["family_id"]).users.find_one({"role": "kid"})
        self.post(self.web, "/switch", "/parent/family")
        self.unlock(self.web, child["_id"], "4321")
        forbidden = self.web.get(path, base_url=HOST, headers=headers)
        self.assertEqual((forbidden.status_code, forbidden.json["location"]), (403, "/me/"))
        self.assertNotIn("mainHtml", forbidden.json)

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

    def test_account_profile_channels_and_password_use_the_system_account(self):
        self.onboard(self.web, "profile-owner")
        owner = self.create_family(self.web, "profile-owner", "家庭")
        self.unlock(self.web, owner["user_id"], "904321")
        page = "/parent/account"
        html = self.get(self.web, page).get_data(as_text=True)
        self.assertIn('class="account-readonly">profile-owner</strong>', html)
        account_info = re.search(r'<section[^>]*id="account-info"[^>]*>(.*?)</section>', html, re.DOTALL)[1]
        self.assertIn('name="username"', account_info)
        self.assertIn("联系方式", account_info)
        self.assertIn("登录方式", account_info)
        self.assertNotIn("修改密码", account_info)
        self.assertEqual(self.get(self.web, "/account/identity").location, page)
        self.assertIn("添加通知渠道", html)
        self.assertIn("修改密码", html)
        for channel_type in ("ntfy", "signal", "gotify", "telegram", "discord", "pushover", "webhook"):
            self.assertIn(f'name="type" value="{channel_type}"', html)
        with patch("app.views.parent.signal_groups", return_value=([{"id": "group.test", "name": "测试"}], None)):
            groups = self.post(self.web, "/parent/signal/groups", page,
                               api_url="https://signal.example.test", number="+8613900139000")
        self.assertEqual(groups.json["groups"][0]["id"], "group.test")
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

        channels = f"/parent/channels/{owner['user_id']}"
        with patch("app.views.parent.deliver", return_value=(True, "HTTP 200")) as send:
            self.post(self.web, channels, page, type="discord", discord__webhook_url="http://localhost/private")
            send.assert_not_called()
            self.post(self.web, channels, page, type="ntfy", ntfy__topic="questly-test-profile")
            send.assert_called_once()
        with self.app.app_context():
            member = family_db(owner["family_id"]).users.find_one({"_id": owner["user_id"]})
            channel_id = member["channels"][0]["id"]
        self.post(self.web, f"{channels}/{channel_id}/edit", page, ntfy__topic="updated-test-topic", enabled="1")
        self.assertIn("updated-test-topic", self.get(self.web, page).get_data(as_text=True))
        self.post(self.web, f"{channels}/{channel_id}/delete", page)
        self.assertNotIn("updated-test-topic", self.get(self.web, page).get_data(as_text=True))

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
