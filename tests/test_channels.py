"""Offline website OAuth, SMS relay and Harmony handoff checks."""
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import test_multifamily as legacy
from app import huawei
from app.db import registry
from app.identities import phone_account, social_account
from app.models import now


@unittest.skipUnless(legacy.URI, "Use a disposable MongoDB replica set")
class ChannelTests(unittest.TestCase):
    get = legacy.MultiFamilyTests.get
    post = legacy.MultiFamilyTests.post
    tearDown = legacy.MultiFamilyTests.tearDown

    def setUp(self):
        legacy.MultiFamilyTests.setUp(self)
        self.messages = []
        self.app.config.update(CONTACT_SENDER=self.messages.append, WECHAT_WEB_ID="web-id",
                               WECHAT_WEB_SECRET="web-secret", WECHAT_PLATFORM_NAMESPACE="platform")
        with self.app.app_context():
            self.root = registry()

    def sms(self, action, **fields):
        return self.post(self.web, "/auth/sms", "/auth/sms", action=action, **fields)

    def test_sms_resend_invalidates_old_code_and_never_shows_number(self):
        with patch("app.identities.secrets.randbelow", side_effect=[123456, 654321]):
            self.sms("send", phone="13800138064")
            html = self.get(self.web, "/auth/sms").get_data(as_text=True)
            self.assertIn("尾号 8064", html)
            self.assertNotIn("13800138064", html)
            self.assertIn("data-sms-wait", html)
            self.sms("resend")
            self.assertEqual(len(self.messages), 1)
            old = self.root.verification_challenges.find_one()
            past = now() - timedelta(seconds=1)
            self.root.verification_challenges.update_one({}, {"$set": {"resend_after": past}})
            self.root.auth_attempts.update_one({"challenge": old["_id"]}, {"$set": {"expires_at": past}})
            self.sms("resend")
        self.assertIsNone(self.root.verification_challenges.find_one(old["_id"]))
        self.assertEqual(len(self.messages), 2)
        self.assertEqual(self.sms("verify", code="123456").location, "/auth/sms")
        self.assertEqual(self.sms("verify", code="654321").location, "/parent/account")
        self.assertEqual(self.root.verification_challenges.count_documents({}), 0)

    def test_expiration_change_and_abuse_limits(self):
        self.sms("send", phone="13800138065")
        self.sms("change")
        self.assertIsNone(self.root.verification_challenges.find_one())
        self.sms("send", phone="13800138066")
        self.root.verification_challenges.update_one({}, {"$set": {"expires_at": now() - timedelta(minutes=1)}})
        self.assertEqual(self.sms("verify", code=self.messages[-1]["code"]).location, "/auth/sms")
        self.sms("send", phone="13800138067")
        for _ in range(7):
            self.sms("verify", code="bad")
        self.sms("verify", code=self.messages[-1]["code"])
        self.assertIsNone(self.root.accounts.find_one())
        self.root.feature_policies.insert_one({"_id": "sms_login", "enabled": False})
        self.assertEqual(self.get(self.web, "/auth/sms").status_code, 404)

    def test_dedicated_relay_token_and_template_rejection_and_recovery(self):
        self.app.config.update(CONTACT_SENDER=None, SMS_DELIVERY_URL="http://sms.test/relay",
                               SMS_DELIVERY_TOKEN="sms-only", CONTACT_DELIVERY_TOKEN="shared",
                               SMS_LOGIN_TEMPLATE="login", SMS_PROFILE_TEMPLATE="verify", SMS_SIGNATURE="Questly")
        self.assertEqual(self.get(self.web, "/auth/sms").status_code, 404)
        self.app.config["SMS_DELIVERY_URL"] = "https://sms.test/relay"
        with patch("app.identities.https_json", side_effect=[{"accepted": False}, {"success": True},
                                                            {"accepted": True}]) as relay:
            self.sms("send", phone="13800138068")
            self.assertIsNone(self.root.verification_challenges.find_one())
            self.sms("send", phone="13800138068")
            url, body, headers = relay.call_args.args
            self.assertEqual(headers["Authorization"], "Bearer sms-only")
            self.assertEqual((body["destination"], body["template_id"], body["signature"]),
                             ("8613800138068", "login", "Questly"))
            self.assertEqual(self.sms("verify", code=body["code"]).location, "/parent/account")
            self.post(self.web, "/parent/account", "/parent/account", action="phone", phone="13800138069")
            self.assertEqual(relay.call_args.args[1]["template_id"], "verify")

    def test_racing_first_sign_ins_create_one_account_per_identity(self):
        def create(kind):
            with self.app.app_context():
                if kind == "sms":
                    return phone_account("8613800138070")[0]["_id"]
                return social_account("wechat", [("web-id", "openid", "same"), ("platform", "unionid", "one")])["_id"]
        with ThreadPoolExecutor(2) as executor:
            for kind in ("sms", "wechat"):
                self.assertEqual(len(set(executor.map(create, (kind, kind)))), 1)
        self.assertEqual(self.root.accounts.count_documents({}), 2)

    def wechat(self, client, result, *, bind=False):
        start = self.post(client, "/auth/wechat/web", "/parent/account" if bind else "/login")
        state = parse_qs(urlsplit(start.location).query)["state"][0]
        path = f"/auth/wechat/callback?state={state}"
        if result:
            path += "&code=synthetic"
        with patch("app.views.identities.https_json", return_value=result) as exchange:
            response = self.get(client, path)
            self.assertEqual(exchange.call_count, int(bool(result)))
            self.assertEqual(self.get(client, path).status_code, 400)
        return response

    def test_openid_only_requires_explicit_binding_then_reuses_the_account(self):
        identity = {"openid": "site-openid", "access_token": "transient"}
        self.assertEqual(self.wechat(self.web, None).location, "/login")
        self.assertEqual(self.wechat(self.web, identity).location, "/login")
        self.assertIsNone(self.root.accounts.find_one())
        self.sms("send", phone="13800138071")
        self.sms("verify", code=self.messages[-1]["code"])
        self.assertEqual(self.wechat(self.web, identity, bind=True).location, "/parent/account")
        self.wechat(self.web, dict(identity, openid="different"), bind=True)
        self.assertEqual(self.root.auth_identities.count_documents({"provider": "wechat"}), 1)
        self.assertEqual(self.wechat(self.app.test_client(), identity).location, "/who")
        self.assertEqual(self.root.accounts.count_documents({}), 1)
        self.assertNotIn("transient", str(self.root.auth_identities.find_one()))

    def test_huawei_quick_login_permission_and_malformed_contact_fallback(self):
        def exchange():
            return self.web.post("/auth/huawei/app/exchange", base_url=legacy.HOST,
                                 json={"flow": "quick", "code": "synthetic"})
        with patch("app.huawei._post", return_value={"resultCode": "60180007"}):
            result = exchange()
            self.assertEqual(result.status_code, 401)
            self.assertIn("普通登录", result.json["error"])
            self.assertNotIn("ticket", result.json)
        with patch("app.huawei._post", return_value={"unionId": "u", "openId": "o", "phoneNumber": "138***",
                                                     "phoneNumberValid": 1}):
            with self.app.app_context():
                self.assertFalse(huawei.verified_quick_identity("synthetic").phone_verified)
            ticket = exchange().json["ticket"]
        self.web.set_cookie("__Host-questly-handoff", ticket, domain="questly.test", secure=True)
        self.assertEqual(self.get(self.web, "/auth/huawei/app/complete").location, "/account/setup")
        self.assertIsNone(self.root.accounts.find_one())
