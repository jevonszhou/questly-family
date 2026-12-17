import base64
import json
import re
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from unittest.mock import Mock, patch

from bson import ObjectId
from werkzeug.security import generate_password_hash

import test_multifamily as legacy
from app import billing, email_delivery, huawei, wechat_pay
from app.db import family_db, registry
from app.families import create_family, issue_invitation, join_family, leave_family, token_key
from app.huawei import AUTHORIZE, TOKEN, TOKEN_INFO, HuaweiIdentity
from app.identities import _proof
from app.models import now
from app.version import RELEASE_NOTES


@unittest.skipUnless(legacy.URI, "Set QUESTLY_TEST_MONGO_URI to a disposable MongoDB replica set")
class UpgradeTests(unittest.TestCase):
    get = legacy.MultiFamilyTests.get
    post = legacy.MultiFamilyTests.post
    huawei = legacy.MultiFamilyTests.huawei
    unlock = legacy.MultiFamilyTests.unlock
    tearDown = legacy.MultiFamilyTests.tearDown

    def setUp(self):
        self.app = legacy.app_for_test()
        self.messages = []
        self.app.config.update(ACCOUNT_ONBOARDING_V2=True, CONTACT_SENDER=self.messages.append)
        self.web = self.app.test_client()

    def sms(self, client, phone):
        self.post(client, "/auth/sms", "/auth/sms", phone=phone)
        return self.post(client, "/auth/sms", "/auth/sms", action="verify", code=self.messages[-1]["code"])

    def test_sms_registers_once_and_email_is_optional(self):
        self.assertEqual(self.sms(self.web, "13800138000").location, "/parent/account")
        self.assertIn("继续使用 Questly", self.get(self.web, "/parent/account").get_data(as_text=True))
        self.assertIn("加入家庭", self.get(self.web, "/who").get_data(as_text=True))
        with self.app.app_context():
            account = registry().accounts.find_one({"phone": "8613800138000"})
            self.assertRegex(account["username"], r"^questly-[0-9a-f]+$")
            self.assertTrue(account["phone_verified_at"])
            self.assertNotIn("email", account)
        self.post(self.web, "/parent/account", "/parent/account", action="username", username="New-Name")
        self.assertEqual(self.sms(self.app.test_client(), "+86 13800138000").location, "/who")
        with self.app.app_context():
            self.assertEqual(registry().accounts.count_documents({}), 1)
            self.assertEqual(registry().accounts.find_one()["username"], "new-name")
            self.assertEqual(registry().verification_challenges.count_documents({}), 0)

    def test_huawei_requires_both_contacts_before_creating_account(self):
        self.assertEqual(self.huawei(self.web, "huawei-return", phone="+8613900139000").location, "/account/setup")
        self.assertEqual(self.get(self.web, "/who").location, "/account/setup")
        setup = self.get(self.web, "/account/setup").get_data(as_text=True)
        self.assertIn('value="+8613900139000"', setup)
        missing_email = self.post(self.web, "/account/setup", "/account/setup", password=legacy.PASSWORD,
                                  confirm_password=legacy.PASSWORD, phone="+8613900139000")
        self.assertIn("请输入有效的邮件地址", missing_email.get_data(as_text=True))
        with self.app.app_context():
            self.assertEqual(registry().accounts.count_documents({}), 0)
            self.assertEqual(registry().auth_identities.count_documents({}), 0)
        self.assertEqual(self.post(self.web, "/account/setup", "/account/setup", password=legacy.PASSWORD,
                                   confirm_password=legacy.PASSWORD, phone="+8613900139000",
                                   email="huawei-return@example.test").location, "/who")
        self.assertEqual(self.get(self.web, "/who").status_code, 200)
        self.assertEqual(self.huawei(self.app.test_client(), "huawei-return").location, "/who")
        with self.app.app_context():
            self.assertEqual(registry().accounts.count_documents({}), 1)
            self.assertEqual(registry().auth_identities.count_documents({"provider": "huawei"}), 1)

    def test_huawei_web_setup_prefills_verified_email_and_requires_matching_passwords(self):
        from cryptography.hazmat.primitives.asymmetric import rsa
        from jwt import encode
        from werkzeug.security import check_password_hash

        self.app.config["ACCOUNT_ONBOARDING_V2"] = False
        start = self.post(self.web, "/auth/huawei/web", "/login")
        query = parse_qs(urlsplit(start.location).query)
        self.assertEqual(query["scope"], ["openid email"])
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        claims = {"iss": huawei.ISSUER, "aud": "web-app", "sub": "web-profile", "iat": int(time.time()),
                  "exp": int(time.time()) + 120, "email": "Parent@Example.test", "email_verified": True}
        token = encode(claims, key, algorithm="RS256", headers={"kid": "test-key"})
        with patch.object(huawei.SIGNING_KEYS, "get_signing_key_from_jwt", return_value=Mock(key=key.public_key())), \
             patch("app.huawei._post", side_effect=[{"access_token": "access", "scope": "openid email", "id_token": token},
                                                   {"client_id": "web-app", "open_id": "open", "union_id": "web-profile"}]):
            callback = self.get(self.web, f"/auth/huawei/callback?state={query['state'][0]}&code=verified")
        self.assertEqual(callback.location, "/account/setup")
        setup = self.get(self.web, "/account/setup").get_data(as_text=True)
        username = re.search(r'name="username" readonly autocomplete="username" value="([^"]+)"', setup)[1]
        self.assertRegex(username, r"^questly-[0-9a-f]{16}$")
        self.assertIn('value="parent@example.test"', setup)
        self.assertIn('name="confirm_password"', setup)
        for confirm in ("", "different-password"):
            rejected = self.post(self.web, "/account/setup", "/account/setup",
                                 password=legacy.PASSWORD, confirm_password=confirm, email="parent@example.test",
                                 phone="13800138202")
            self.assertIn("两次输入的登录密码不一致", rejected.get_data(as_text=True))
        with self.app.app_context():
            self.assertIsNone(registry().accounts.find_one({"huawei_union_id": "web-profile"}))
        saved = self.post(self.web, "/account/setup", "/account/setup", username="forged", password=legacy.PASSWORD,
                          confirm_password=legacy.PASSWORD, email="parent@example.test", phone="13800138202")
        self.assertEqual(saved.location, "/who")
        self.assertEqual(self.huawei(self.app.test_client(), "web-profile", email="replacement@example.test").location, "/who")
        with self.app.app_context():
            root = registry()
            account = root.accounts.find_one({"huawei_union_id": "web-profile"})
            self.assertEqual(account["username"], username)
            self.assertEqual(account["email"], "parent@example.test")
            self.assertIsNotNone(account["email_verified_at"])
            self.assertTrue(check_password_hash(account["password_hash"], legacy.PASSWORD))
            self.assertEqual(root.account_sessions.count_documents({"setup_contacts": {"$exists": True}}), 0)
        self.assertEqual(self.post(self.web, "/parent/account", "/parent/account", action="username",
                                   username="new-web-name").location, "/parent/account")
        self.assertEqual(self.post(self.app.test_client(), "/login", "/login", identity="new-web-name",
                                   password=legacy.PASSWORD).location, "/who")

    def test_huawei_setup_does_not_mark_edited_contacts_verified(self):
        self.assertEqual(self.huawei(self.web, "huawei-phone", phone="+8613800138011", phone_verified=True,
                                     email="huawei@example.test", email_verified=True).location, "/account/setup")
        result = self.post(self.web, "/account/setup", "/account/setup", password=legacy.PASSWORD,
                           confirm_password=legacy.PASSWORD, phone="+8613800138011", email="edited@example.test")
        self.assertEqual(result.location, "/who")
        with self.app.app_context():
            account = registry().accounts.find_one({"huawei_union_id": "huawei-phone"})
            self.assertEqual(account["phone"], "8613800138011")
            self.assertIsNotNone(account["phone_verified_at"])
            self.assertEqual(account["email"], "edited@example.test")
            self.assertNotIn("email_verified_at", account)

    def test_huawei_exit_discards_setup_without_creating_or_binding_an_account(self):
        self.assertEqual(self.huawei(self.web, "cancelled-huawei", phone="+8613800138203", email="cancel@example.test").location,
                         "/account/setup")
        markup = self.get(self.web, "/account/setup").get_data(as_text=True)
        self.assertRegex(markup, r'(?s)保存并继续</button>.*action="/logout".*退出系统</button>.*</section>')
        old_cookie = self.web.get_cookie("session", domain="questly.test")
        self.assertEqual(self.post(self.web, "/logout", "/account/setup").location, "/login")
        self.assertEqual(self.get(self.web, "/login").status_code, 200)
        other = self.app.test_client()
        other.set_cookie("session", old_cookie.value, domain="questly.test", secure=True)
        self.assertEqual(self.get(other, "/account/setup").location, "/login")
        with self.app.app_context():
            root = registry()
            self.assertEqual(root.accounts.count_documents({}), 0)
            self.assertEqual(root.auth_identities.count_documents({}), 0)
            self.assertEqual(root.capabilities.count_documents({"kind": "huawei-setup"}), 0)

    def test_registration_creates_a_pending_account_and_requires_email_activation(self):
        supplied = {"username": "Email-Parent", "phone": "13800138204", "email": "Parent@Example.test",
                    "password": legacy.PASSWORD}
        login_markup = self.get(self.web, "/login").get_data(as_text=True)
        self.assertIn('>立即登录</button>', login_markup)
        self.assertRegex(login_markup, r'<a[^>]+href="/register"[^>]*>点击注册</a>')
        register_markup = self.get(self.web, "/register").get_data(as_text=True)
        self.assertNotIn('name="username"', register_markup)
        self.assertNotIn('name="phone"', register_markup)
        self.assertIn('name="code"', register_markup)
        invalid = self.post(self.web, "/register", "/register", **supplied, confirm_password="wrong-password")
        self.assertIn("两次输入的登录密码不一致", invalid.get_data(as_text=True))
        missing_code = self.post(self.web, "/register", "/register", **supplied, confirm_password=legacy.PASSWORD)
        self.assertIn("请获取并输入", missing_code.get_data(as_text=True))
        self.assertEqual(self.messages, [])
        self.post(self.web, "/register", "/register", action="send-code", email=supplied["email"])
        email = self.messages[-1]
        self.assertEqual({key: email[key] for key in ("kind", "purpose", "destination")},
                         {"kind": "email", "purpose": "registration", "destination": "parent@example.test"})
        self.assertRegex(email["code"], r"^[0-9]{6}$")
        other = self.app.test_client()
        for browser, address in ((other, supplied["email"]), (self.web, "different@example.test")):
            rejected = self.post(browser, "/register", "/register", **{**supplied, "email": address},
                                 code=email["code"], confirm_password=legacy.PASSWORD)
            self.assertEqual(rejected.status_code, 200)
        with self.app.app_context():
            self.assertEqual(registry().accounts.count_documents({}), 0)
        self.assertEqual(self.post(self.web, "/register", "/register", **supplied,
                                   code=email["code"], confirm_password=legacy.PASSWORD).location, "/account/activate")
        activation = self.messages[-1]
        self.assertEqual(activation["purpose"], "activation-link")
        self.assertNotIn("code", activation)
        link = urlsplit(activation["link"])
        self.assertEqual((link.scheme, link.netloc, link.path), ("https", "questly.test", "/account/activate"))
        form = {key: values[0] for key, values in parse_qs(link.query).items()}
        self.assertEqual(self.post(other, "/login", "/login", identity="parent@example.test",
                                   password=legacy.PASSWORD).location, "/account/activate")
        self.assertEqual(self.get(other, "/who").location, "/login")
        self.assertEqual(self.get(other, link.path + "?" + link.query).headers["Referrer-Policy"], "no-referrer")
        with self.app.app_context():
            pending = registry().accounts.find_one({"email": "parent@example.test"})
            self.assertTrue(pending["email_activation_pending"])
            self.assertRegex(pending["username"], r"^questly-[0-9a-f]{16}$")
            self.assertNotIn("phone", pending)
            self.assertNotIn("email_verified_at", pending)
        self.assertEqual(self.post(other, "/account/activate", "/account/activate",
                                   action="confirm-link", **form).location, "/login")
        replay = self.post(other, "/account/activate", "/account/activate", action="confirm-link", **form)
        self.assertIn("激活链接无效", replay.get_data(as_text=True))
        self.assertEqual(self.post(other, "/login", "/login", identity="parent@example.test",
                                   password=legacy.PASSWORD).location, "/who")

    def test_activation_can_resend_after_delivery_failure(self):
        form = {"email": "retry@example.test",
                "password": legacy.PASSWORD, "confirm_password": legacy.PASSWORD}
        self.post(self.web, "/register", "/register", action="send-code", email=form["email"])
        form["code"] = self.messages[-1]["code"]
        self.app.config["CONTACT_SENDER"] = Mock(side_effect=OSError("gateway temporarily unavailable"))
        self.assertEqual(self.post(self.web, "/register", "/register", **form).location, "/account/activate")
        with self.app.app_context():
            root = registry()
            self.assertTrue(root.accounts.find_one({"email": form["email"]})["email_activation_pending"])
            self.assertEqual(root.verification_challenges.count_documents({"purpose": "activation-link"}), 0)
        self.app.config["CONTACT_SENDER"] = self.messages.append
        self.post(self.web, "/account/activate", "/account/activate", action="resend", email=form["email"])
        values = {key: vals[0] for key, vals in parse_qs(urlsplit(self.messages[-1]["link"]).query).items()}
        self.assertEqual(self.post(self.web, "/account/activate", "/account/activate",
                                   action="confirm-link", **values).location, "/login")

    def test_existing_pending_account_can_use_its_legacy_activation_code(self):
        email = "legacy-activation@example.test"
        with self.app.app_context():
            root = registry()
            account_id = root.accounts.insert_one({
                "username": "legacy-pending", "email": email, "email_activation_pending": True,
            }).inserted_id
            key = f"email-activation:{account_id}"
            root.verification_challenges.insert_one({
                "_id": key, "kind": "email", "purpose": "activation", "destination": email,
                "proof": _proof("012345", key), "expires_at": now() + timedelta(minutes=10),
            })
        self.assertEqual(self.post(self.web, "/account/activate", "/account/activate",
                                   email=email, code="012345").location, "/login")

    def test_huawei_binding_reauthenticates_and_keeps_the_existing_account(self):
        self.app.config["ACCOUNT_ONBOARDING_V2"] = False
        with self.app.app_context():
            account_id = registry().accounts.insert_one({"username": "existing-parent",
                "password_hash": generate_password_hash(legacy.PASSWORD)}).inserted_id
        self.assertEqual(self.post(self.web, "/login", "/login", identity="existing-parent",
                                   password=legacy.PASSWORD).location, "/who")
        start = self.post(self.web, "/auth/huawei/web", "/parent/account", bind="yes")
        self.assertEqual(start.location.split("?")[0], AUTHORIZE)
        state = parse_qs(urlsplit(start.location).query)["state"][0]
        retry = self.get(self.web, f"/auth/huawei/callback?state={state}&error=login_required")
        self.assertEqual(retry.location.split("?")[0], AUTHORIZE)
        new_state = parse_qs(urlsplit(retry.location).query)["state"][0]
        self.assertNotEqual(new_state, state)
        self.assertEqual(self.get(self.web, f"/auth/huawei/callback?state={state}&code=old").status_code, 400)
        self.assertEqual(self.get(self.app.test_client(), f"/auth/huawei/callback?state={new_state}&code=foreign").status_code, 400)
        with patch("app.huawei._post", side_effect=[{"access_token": "issued-token"}, {
            "client_id": "web-app", "type": 0, "open_id": "open", "union_id": "bind-union",
        }]) as provider:
            result = self.get(self.web, f"/auth/huawei/callback?state={new_state}&code=verified")
        self.assertEqual(result.location, "/parent/account")
        self.assertEqual([call.args[0] for call in provider.call_args_list], [TOKEN, TOKEN_INFO])
        self.assertIn("华为账号已关联。", self.get(self.web, "/parent/account").get_data(as_text=True))
        self.assertEqual(self.huawei(self.app.test_client(), "bind-union").location, "/who")
        with self.app.app_context():
            root = registry()
            self.assertEqual(root.accounts.count_documents({}), 1)
            self.assertEqual(root.accounts.find_one({"huawei_union_id": "bind-union"})["_id"], account_id)
            self.assertEqual(root.auth_identities.find_one({"provider": "huawei"})["account_id"], account_id)

    def test_huawei_binding_only_restarts_once_after_provider_rejects_code(self):
        self.sms(self.web, "13800138101")
        start = self.post(self.web, "/auth/huawei/web", "/parent/account", bind="yes")
        state = parse_qs(urlsplit(start.location).query)["state"][0]
        failure = HTTPError(TOKEN, 400, "Bad Request", None, BytesIO(b'{"error":"1101","sub_error":20155}'))
        with patch("app.huawei._post", side_effect=failure):
            retry = self.get(self.web, f"/auth/huawei/callback?state={state}&code=expired")
        self.assertEqual(retry.location.split("?")[0], AUTHORIZE)
        new_state = parse_qs(urlsplit(retry.location).query)["state"][0]
        self.assertEqual(self.get(self.web, f"/auth/huawei/callback?state={new_state}").location, "/parent/account")
        self.assertEqual(self.get(self.web, f"/auth/huawei/callback?state={new_state}").status_code, 400)

    def test_huawei_binding_cancellation_and_account_conflict_are_distinct(self):
        self.sms(self.web, "13800138102")
        with self.app.app_context():
            existing = registry().accounts.insert_one({"username": "another-parent", "huawei_union_id": "already-linked"}).inserted_id
        for query, message in (("error=1107", "华为授权已取消"), ("code=verified", "此登录方式已属于其他账号")):
            start = self.post(self.web, "/auth/huawei/web", "/parent/account", bind="yes")
            state = parse_qs(urlsplit(start.location).query)["state"][0]
            with patch("app.views.cloud.huawei.verified_identity", return_value=HuaweiIdentity("already-linked")) as provider:
                response = self.get(self.web, f"/auth/huawei/callback?state={state}&{query}")
            self.assertEqual(response.location, "/parent/account")
            self.assertEqual(provider.call_count, int(query == "code=verified"))
            self.assertIn(message, self.get(self.web, "/parent/account").get_data(as_text=True))
        with self.app.app_context():
            root = registry()
            self.assertEqual(root.accounts.find_one({"huawei_union_id": "already-linked"})["_id"], existing)
            self.assertEqual(root.auth_identities.count_documents({"provider": "huawei"}), 0)

    def test_wechat_callback_consumes_state_and_deduplicates_identity(self):
        self.app.config.update(WECHAT_WEB_ID="wechat-web", WECHAT_WEB_SECRET="test",
                               WECHAT_PLATFORM_NAMESPACE="test-platform")
        with patch("app.views.identities.https_json", return_value={"access_token": "verified",
                "openid": "wechat-open", "unionid": "wechat-union"}) as gateway:
            for client in (self.web, self.app.test_client()):
                start = self.post(client, "/auth/wechat/web", "/login")
                state = parse_qs(urlsplit(start.location).query)["state"][0]
                callback = f"/auth/wechat/callback?state={state}&code=verified"
                self.assertEqual(self.get(client, callback).location, "/parent/account")
                self.assertEqual(self.get(client, callback).status_code, 400)
        self.assertEqual(gateway.call_count, 2)
        with self.app.app_context():
            self.assertEqual(registry().accounts.count_documents({}), 1)
            self.assertEqual(registry().auth_identities.count_documents({"provider": "wechat"}), 2)

    def test_optional_email_proof_is_browser_bound_and_unique(self):
        another = self.app.test_client()
        self.sms(self.web, "13800138007")
        self.sms(another, "13800138008")
        for client in (self.web, another):
            self.post(client, "/parent/account", "/parent/account", action="email", email="HOME@example.test")
            link = urlsplit(self.messages[-1]["link"])
            inputs = {key: values[0] for key, values in parse_qs(link.query).items()}
            if client is self.web:
                self.post(another, link.path, link.path + "?" + link.query, **inputs)
                with self.app.app_context():
                    self.assertEqual(registry().accounts.count_documents({"email": "home@example.test"}), 0)
            self.assertEqual(self.post(client, link.path, link.path + "?" + link.query, **inputs).status_code, 302)
        with self.app.app_context():
            root = registry()
            self.assertEqual(root.accounts.count_documents({"email": "home@example.test"}), 1)
            verified = root.accounts.find_one({"email": "home@example.test"})
            self.assertEqual(verified["phone"], "8613800138007")
            self.assertIsNotNone(verified["email_verified_at"])

    def test_single_use_invitation_grants_parent_access_and_leave_revokes_it(self):
        clients = [self.web, self.app.test_client(), self.app.test_client()]
        for client, phone in zip(clients, ("13800138001", "13800138002", "13800138003")):
            self.assertEqual(self.sms(client, phone).location, "/parent/account")
        with self.app.app_context():
            accounts = [registry().accounts.find_one({"phone": f"861380013800{i}"})["_id"] for i in range(1, 4)]
            family = create_family(accounts[0], "家庭", "Asia/Shanghai", "创建者", "8899")
            code = issue_invitation(family, accounts[0])

        def join(index):
            with self.app.app_context():
                try:
                    join_family(accounts[index], code, "邀请家长", "4567")
                    return index
                except ValueError:
                    return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            successes = [index for index in pool.map(join, (1, 2)) if index is not None]
        self.assertEqual(len(successes), 1)
        joined = successes[0]
        with self.app.app_context():
            root = registry()
            member = root.memberships.find_one({"account_id": accounts[joined]})
            self.assertEqual(member["role"], "parent")
            self.assertIsNone(create_family(accounts[joined], "重复家庭", "Asia/Shanghai", "家长", "4321"))
        joined_web = clients[joined]
        self.assertEqual(self.unlock(joined_web, member["user_id"], "4567").location, "/parent/")
        invitations = self.post(joined_web, "/parent/family", "/parent/family", action="invite").get_data(as_text=True)
        self.assertIn("邀请码", invitations)
        with self.app.app_context():
            issued = root.family_invitations.find_one({"issued_by": accounts[joined], "status": "open"})
            creator = root.memberships.find_one({"account_id": accounts[0]})
        self.assertEqual(self.unlock(self.web, creator["user_id"], "8899").location, "/parent/")
        revoke = f"/parent/family/invites/{issued['_id']}/revoke"
        self.assertIn(revoke, invitations)
        self.assertNotIn(revoke, self.get(self.web, "/parent/family").get_data(as_text=True))
        self.post(self.web, revoke, "/parent/family")
        other_pin = f"/parent/family/parents/{member['user_id']}"
        self.assertNotIn(other_pin, self.get(self.web, "/parent/account").get_data(as_text=True))
        self.assertEqual(self.post(self.web, other_pin, "/parent/account", action="pin", pin="7777").status_code, 404)
        with self.app.app_context():
            self.assertEqual(root.family_invitations.count_documents({"issued_by": accounts[joined], "status": "open"}), 1)
            leave_family(accounts[joined], family)
            self.assertEqual(root.family_invitations.count_documents({"issued_by": accounts[joined], "status": "revoked"}), 1)
            self.assertEqual(root.memberships.find_one({"_id": member["_id"]})["status"], "left")
        self.assertEqual(self.get(joined_web, f"/hi/{member['user_id']}").location, "/who")
        self.assertIn("加入家庭", self.get(joined_web, "/who").get_data(as_text=True))

    def test_last_parent_archives_family_and_keeps_history(self):
        self.assertEqual(self.sms(self.web, "13800138006").location, "/parent/account")
        with self.app.app_context():
            root = registry()
            account = root.accounts.find_one()["_id"]
            family = create_family(account, "原家庭", "Asia/Shanghai", "家长", "8899")
            member = root.memberships.find_one({"account_id": account})
            invite = issue_invitation(family, account)
            preserved = family_db(family).quests.insert_one({"title": "历史任务"}).inserted_id
        self.assertEqual(self.unlock(self.web, member["user_id"], "8899").location, "/parent/")
        self.assertEqual(self.post(self.web, "/family/leave", "/parent/family", confirm="yes").location, "/who")
        self.assertIn("创建家庭", self.get(self.web, "/who").get_data(as_text=True))
        with self.app.app_context():
            self.assertEqual(root.families.find_one({"_id": family})["status"], "archived")
            self.assertEqual(root.family_invitations.find_one({"_id": token_key(invite)})["status"], "revoked")
            self.assertEqual(family_db(family).quests.find_one({"_id": preserved})["title"], "历史任务")
            self.assertNotEqual(create_family(account, "新家庭", "Asia/Shanghai", "家长", "8899"), family)

    def test_order_snapshot_signed_events_and_full_refund(self):
        channel = Mock()
        channel.setting.side_effect = {"MERCHANT_ID": "m1", "APP_ID": "a1"}.__getitem__
        self.app.config["PAYMENT_GATEWAY"] = channel
        with self.app.app_context():
            root = registry()
            family, payer = ObjectId(), ObjectId()
            first_price = root.membership_prices.insert_one({"plan": "month", "name": "月度",
                "days": 30, "amount": 600, "online": True, "active": True,
                "effective_at": now() - timedelta(minutes=1)}).inserted_id
            first = billing.place_order(payer, family, first_price, "order-one")
            new_price = root.membership_prices.insert_one({"plan": "month", "name": "月度",
                "days": 30, "amount": 900, "online": True, "active": True, "effective_at": now()}).inserted_id
            second = billing.place_order(payer, family, new_price, "order-two")
            self.assertEqual(billing.place_order(payer, family, new_price, "order-one")["amount"], 600)

            paid_at = now()
            for order, txid in ((first, "tx1"), (second, "tx2")):
                paid = {"out_trade_no": order["_id"], "mchid": "m1", "appid": "a1", "transaction_id": txid,
                        "amount": {"total": order["amount"], "currency": "CNY"},
                        "success_time": paid_at.isoformat(), "trade_state": "SUCCESS"}
                with self.assertRaises(ValueError):
                    billing.apply_notification(txid, "TRANSACTION.SUCCESS", {**paid, "mchid": "wrong"})
                billing.apply_notification(txid, "TRANSACTION.SUCCESS", paid)
                billing.apply_notification(txid, "TRANSACTION.SUCCESS", paid)
            self.assertAlmostEqual((billing.entitlement_end(family) - paid_at).total_seconds(), 60 * 86400, delta=1)
            order = root.payment_orders.find_one({"_id": first["_id"]})
            refund = billing.create_refund(order, "整单退款")
            self.assertEqual(refund["amount"], 600)
            self.assertEqual(billing.create_refund(order, "重复申请")["_id"], refund["_id"])
            payload = {"out_trade_no": order["_id"], "out_refund_no": refund["_id"], "transaction_id": "tx1",
                       "refund_status": "SUCCESS", "amount": {"total": 600, "refund": 600}}
            with self.assertRaises(ValueError):
                billing.apply_notification("refund1", "REFUND.SUCCESS", {**payload, "amount": {"total": 600, "refund": 100}})
            billing.apply_notification("refund1", "REFUND.SUCCESS", payload)
            billing.apply_notification("refund1", "REFUND.SUCCESS", payload)
            self.assertAlmostEqual((billing.entitlement_end(family) - paid_at).total_seconds(), 30 * 86400, delta=1)
            self.assertFalse(root.payment_orders.find_one({"_id": second["_id"]}).get("refunded_at"))

    def test_checkout_http_scopes_orders_to_payer_and_analysis_to_family(self):
        payer, other = self.web, self.app.test_client()
        self.sms(payer, "13800138009")
        self.sms(other, "13800138010")
        channel = Mock()
        channel.setting.side_effect = {"MERCHANT_ID": "merchant", "APP_ID": "app"}.__getitem__
        channel.create_order.return_value = "weixin://wxpay/test"
        self.app.config["PAYMENT_GATEWAY"] = channel
        with self.app.app_context():
            root = registry()
            accounts = {row["phone"]: row["_id"] for row in root.accounts.find({})}
            owner = accounts["8613800138009"]
            family = create_family(owner, "原家庭", "Asia/Shanghai", "创建家长", "8899")
            other_id = accounts["8613800138010"]
            code = issue_invitation(family, owner)
            self.assertIn("原家庭", self.post(other, "/who/join", "/who", code=code).get_data(as_text=True))
            self.assertEqual(self.post(other, "/who/join", "/who", code=code, confirm="yes", display_name="另一位家长",
                                       pin="4321").location, "/who")
            members = {row["account_id"]: row["user_id"] for row in root.memberships.find({"family_id": family})}
            price = root.membership_prices.insert_one({"plan": "month", "name": "月度会员", "days": 30, "amount": 600,
                                                       "online": True, "active": True, "effective_at": now()}).inserted_id
        self.assertEqual(self.unlock(payer, members[owner], "8899").location, "/parent/")
        self.assertEqual(self.unlock(other, members[other_id], "4321").location, "/parent/")
        self.assertEqual(self.get(other, "/membership/analysis").status_code, 404)
        family_page = self.get(other, "/parent/family").get_data(as_text=True)
        self.assertIn('id="family-invitations"', family_page)
        self.assertIn('action="/family/leave"', family_page)
        self.assertNotIn('href="/family/invitations"', family_page)
        self.assertNotIn("添加家长", family_page)
        self.assertNotIn("家庭会员", family_page)
        self.app.config.update(SUPPORT_QQ_GROUP="123456", SUPPORT_TELEGRAM_URL="https://t.me/questly_test",
                               SUPPORT_EMAIL="support@example.test")
        settings_page = self.get(payer, "/parent/settings").get_data(as_text=True)
        released = RELEASE_NOTES[0][1]
        date_markup = f'datetime="{released.isoformat()}" title="{released.year}年{released.month}月{released.day}日"'
        for content in ('href="/membership"', "Questly Pro", "关于应用", "更新日志", date_markup, "123456",
                        'href="https://t.me/questly_test"', 'href="mailto:support@example.test"', 'href="/privacy"'):
            self.assertIn(content, settings_page)
        self.assertNotIn('action="/membership/orders"', settings_page)
        self.assertIn("隐私政策", self.get(self.app.test_client(), "/privacy").get_data(as_text=True))
        payment = self.get(payer, "/membership").get_data(as_text=True)
        self.assertIn('id="family-membership"', payment)
        self.assertIn("月度会员", payment)
        key = re.search(r'name="idempotency_key" value="([0-9a-f]+)"', payment)[1]
        purchase = self.post(payer, "/membership/orders", "/membership", price_id=str(price), idempotency_key=key)
        self.assertTrue(purchase.location.startswith("/membership/orders/"))
        order_path = purchase.location
        self.assertEqual(self.get(other, order_path).status_code, 404)
        self.assertIn("<svg", self.post(payer, order_path + "/qr", order_path).get_data(as_text=True))
        order_id = order_path.rsplit("/", 1)[-1]
        channel.query_order.return_value = {"trade_state": "SUCCESS", "out_trade_no": order_id, "mchid": "merchant",
            "appid": "app", "amount": {"total": 600, "currency": "CNY"}, "transaction_id": "tx",
            "success_time": now().isoformat()}
        self.assertEqual(self.post(payer, order_path + "/refresh", order_path).location, order_path)
        with self.app.app_context():
            db = family_db(family)
            stamp = now()
            child = ObjectId()
            db.transactions.insert_many([
                {"kid_id": child, "kind": kind, "delta": delta, "created_at": stamp}
                for kind, delta in (("quest", 10), ("redeem", -4), ("refund", 4))
            ])
            from app.views.billing import analysis_data
            from datetime import timezone
            totals = analysis_data(db, timezone.utc)["totals"]
            self.assertEqual((totals["earned"], totals["refunded"], totals["net"]), (10, 4, 10))
        self.assertNotIn("/membership/analysis", payment)
        self.assertEqual(self.get(other, "/membership/analysis").status_code, 404)
        self.assertEqual(self.post(other, order_path + "/refund", "/parent/settings", reason="不允许代退款").status_code, 404)
        self.assertEqual(self.post(payer, order_path + "/refund", order_path, reason="整单退款").location, order_path)
        self.assertIn("待处理", self.get(payer, order_path).get_data(as_text=True))

    def test_operator_login_is_independent_and_audited(self):
        self.app.config.update(OPS_PASSWORD_HASH=generate_password_hash("test-operator-password"),
                               OPS_TOTP_SECRET="test-secret", OPS_ROLE="admin")
        self.sms(self.web, "13800138005")
        self.assertEqual(self.get(self.web, "/ops").location, "/ops/login")
        with patch("app.views.ops._totp_step", return_value=12345):
            result = self.post(self.web, "/ops/login", "/ops/login", password="test-operator-password", code="123456")
            self.assertEqual(result.location, "/ops")
            replay = self.post(self.app.test_client(), "/ops/login", "/ops/login",
                               password="test-operator-password", code="123456")
            self.assertEqual(replay.status_code, 403)
        for section in ("invitations", "accounts", "families", "refunds"):
            path = f"/ops?section={section}"
            result = self.web.get(path, base_url=legacy.HOST, headers={"X-Questly-Partial": "main-v1"})
            self.assertEqual(result.json["shell"], "ops")
            self.assertIn("data-preview-get", result.json["mainHtml"])
            self.assertNotIn("ops-sidebar", result.json["mainHtml"])
            self.assertIn(result.json["scope"], self.get(self.web, path).get_data(as_text=True))
        dashboard = self.get(self.web, "/ops")
        self.assertEqual(dashboard.status_code, 200)
        for content in ('<dt>注册用户</dt><dd>1</dd>', '<dt>活跃用户</dt><dd>1</dd>',
                        '<dt>会员家庭</dt><dd>0</dd>', 'aria-label="家庭清单"', 'aria-label="近期操作"'):
            self.assertIn(content, dashboard.get_data(as_text=True))
        response = self.post(self.web, "/ops/configuration", "/ops", feature="new_orders", enabled="no", reason="暂停测试")
        self.assertEqual(response.location, "/ops")
        with self.app.app_context():
            self.assertFalse(billing.feature_enabled("new_orders"))
            self.assertEqual(registry().ops_audit_logs.count_documents({"target": "new_orders"}), 1)
            account_id = registry().accounts.insert_one({"username": "questly-new", "email": "profile@example.test"}).inserted_id
        self.assertIn("questly-new", self.get(self.web, "/ops?q=profile%40example.test").get_data(as_text=True))
        account_path = f"/ops/accounts/{account_id}"
        self.assertEqual(self.post(self.web, account_path, "/ops", action="profile", username="Updated-Account",
                                   phone="13900138008", reason="账号本人请求修改").location, "/ops")
        self.assertEqual(self.post(self.web, account_path, "/ops", action="profile", username="another-name",
                                   phone="13800138005", reason="测试重复手机号").location, "/ops")
        with self.app.app_context():
            root = registry()
            self.assertIsNotNone(root.accounts.find_one({"phone": "8613800138005"}).get("last_active_at"))
            account = root.accounts.find_one({"_id": account_id})
            self.assertEqual(account["phone"], "8613900138008")
            self.assertEqual(account["username"], "updated-account")
            self.assertNotIn("phone_verified_at", account)
            self.assertEqual(root.ops_audit_logs.count_documents({"target": str(account_id), "action": "account:profile"}), 1)

    def test_reconcile_closes_expired_orders_and_reuses_refund_reference(self):
        channel = Mock()
        self.app.config["PAYMENT_GATEWAY"] = channel
        created = now() - timedelta(hours=1)
        with self.app.app_context():
            root = registry()
            root.payment_orders.insert_many([
                {"_id": "expired-order", "status": "pending", "created_at": created, "expires_at": created},
                {"_id": "paid-order", "status": "paid", "paid_at": created, "transaction_id": "paid-tx",
                 "mchid": "merchant", "appid": "app", "amount": 600, "currency": "CNY"},
            ])
            root.refunds.insert_one({"_id": "original-refund", "order_id": "paid-order", "status": "processing",
                                     "updated_at": created, "amount": 600, "currency": "CNY"})
        paid = {"trade_state": "SUCCESS", "out_trade_no": "paid-order", "mchid": "merchant", "appid": "app",
                "amount": {"total": 600, "currency": "CNY"}, "transaction_id": "paid-tx",
                "success_time": created.isoformat()}
        channel.query_order.side_effect = [{"trade_state": "NOTPAY"}, {"trade_state": "CLOSED"}, paid]
        channel.query_refund.side_effect = HTTPError("https://provider.test", 404, "not found", None, None)
        channel.request_refund.return_value = {"out_trade_no": "paid-order", "out_refund_no": "original-refund",
            "transaction_id": "paid-tx", "status": "SUCCESS", "amount": {"total": 600, "refund": 600}}
        result = self.app.test_cli_runner().invoke(args=["reconcile-payments"])
        self.assertEqual(result.exit_code, 0, str(result.exception or result.output))
        channel.close_order.assert_called_once()
        self.assertEqual(channel.request_refund.call_args.args[1]["_id"], "original-refund")
        with self.app.app_context():
            self.assertEqual(root.payment_orders.find_one({"_id": "expired-order"})["status"], "closed")
            self.assertEqual(root.refunds.find_one({"_id": "original-refund"})["status"], "succeeded")
            self.assertEqual(root.payment_review.count_documents({}), 0)

    def test_migration_is_read_only_until_apply_and_idempotent(self):
        with self.app.app_context():
            root = registry()
            account_id = root.accounts.insert_one({"username": "legacy-parent", "huawei_union_id": "legacy",
                                                   "phone": "13800238000", "email": "TEST@Example.test"}).inserted_id
            family = create_family(account_id, "旧家庭", "Asia/Shanghai", "家长", "8899")
            member = root.memberships.find_one({"account_id": account_id})
            root.memberships.update_one({"_id": member["_id"]}, {"$unset": {"status": ""}})
            root.families.update_one({"_id": family}, {"$unset": {"created_by_account_id": ""}})
        runner = self.app.test_cli_runner()
        report = runner.invoke(args=["account-upgrade"])
        self.assertEqual(report.exit_code, 0, str(report.exception or report.output))
        self.assertNotIn("Example", report.output)
        with self.app.app_context():
            self.assertNotIn("status", root.memberships.find_one({"_id": member["_id"]}))
            self.assertEqual(root.auth_identities.count_documents({}), 0)
        for _ in range(2):
            apply = runner.invoke(args=["account-upgrade", "--apply"])
            self.assertEqual(apply.exit_code, 0, str(apply.exception or apply.output))
        with self.app.app_context():
            self.assertEqual(root.memberships.find_one({"_id": member["_id"]})["user_id"], member["user_id"])
            self.assertEqual(root.families.find_one({"_id": family})["created_by_account_id"], account_id)
            self.assertEqual(root.auth_identities.count_documents({"provider": "huawei", "account_id": account_id}), 1)
            self.assertEqual(root.accounts.find_one({"_id": account_id})["phone"], "8613800238000")
        self.assertEqual(self.huawei(self.web, "legacy").location, "/who")


class SMTPDeliveryTests(unittest.TestCase):
    def test_activation_uses_authenticated_tls_and_includes_the_code(self):
        app = legacy.app_for_test()
        self.addCleanup(app.extensions["mongo_client"].close)
        app.config.update(EMAIL_SMTP_HOST="mail.example.test", EMAIL_SMTP_USERNAME="mailer",
                          EMAIL_SMTP_PASSWORD="fixture-only", EMAIL_SMTP_FROM="account@example.test")
        payload = {"kind": "email", "purpose": "registration", "destination": "parent@example.test", "code": "061234"}
        with app.app_context():
            for port, constructor, calls in (("465", "SMTP_SSL", ["login", "send_message"]),
                                             ("587", "SMTP", ["starttls", "login", "send_message"])):
                app.config["EMAIL_SMTP_PORT"] = port
                with patch.object(email_delivery.smtplib, constructor) as connect:
                    relay = connect.return_value.__enter__.return_value
                    self.assertTrue(email_delivery.enabled())
                    email_delivery.send(payload)
                    self.assertEqual(connect.call_args.args, ("mail.example.test", int(port)))
                    self.assertEqual([call[0] for call in relay.method_calls], calls)
                    self.assertEqual(relay.login.call_args.args, ("mailer", "fixture-only"))
                    sent = relay.send_message.call_args.args[0]
                    self.assertEqual(sent["To"].addresses[0].addr_spec, "parent@example.test")
                    self.assertIn("061234", sent.get_content())
                    link = "https://questly.test/account/activate?account=example&token=fixture"
                    email_delivery.send({"kind": "email", "purpose": "activation-link",
                                         "destination": "parent@example.test", "link": link})
                    activation = relay.send_message.call_args.args[0]
                    self.assertEqual(activation["Subject"], "激活你的 Questly 账号")
                    self.assertIn(link, activation.get_content())
                    email_delivery.send({"kind": "email", "purpose": "password-reset",
                                         "destination": "parent@example.test", "code": "001234"})
                    recovery = relay.send_message.call_args.args[0]
                    self.assertIn("找回密码", recovery["Subject"])
                    self.assertIn("001234", recovery.get_content())
                    self.assertIn("10 分钟", recovery.get_content())


class WeChatSignatureTests(unittest.TestCase):
    def test_encrypted_notification_requires_signature(self):
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding, rsa
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        app = legacy.app_for_test()
        self.addCleanup(app.extensions["mongo_client"].close)
        private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        aes = b"01234567890123456789012345678901"
        resource = {"out_trade_no": "example"}
        ciphertext = AESGCM(aes).encrypt(b"nonce-12byte", json.dumps(resource).encode(), b"transaction")
        body = json.dumps({"id": "notification", "event_type": "TRANSACTION.SUCCESS", "resource": {
            "algorithm": "AEAD_AES_256_GCM", "nonce": "nonce-12byte", "associated_data": "transaction",
            "ciphertext": base64.b64encode(ciphertext).decode(),
        }}).encode()
        timestamp, nonce = str(int(time.time())), "message-nonce"
        signed = f"{timestamp}\n{nonce}\n".encode() + body + b"\n"
        signature = private.sign(signed, padding.PKCS1v15(), hashes.SHA256())
        headers = {"Wechatpay-Timestamp": timestamp, "Wechatpay-Nonce": nonce,
                   "Wechatpay-Serial": "test-key", "Wechatpay-Signature": base64.b64encode(signature).decode()}
        with TemporaryDirectory() as temporary, app.app_context():
            public = Path(temporary) / "key.pem"
            public.write_bytes(private.public_key().public_bytes(serialization.Encoding.PEM,
                                                                 serialization.PublicFormat.SubjectPublicKeyInfo))
            app.config.update(WECHAT_PAY_API_V3_KEY=aes.decode(), WECHAT_PAY_PUBLIC_KEY_ID="test-key",
                              WECHAT_PAY_PUBLIC_KEY_FILE=str(public))
            self.assertEqual(wechat_pay.notify(headers, body), ("notification", "TRANSACTION.SUCCESS", resource))
            with self.assertRaises(ValueError):
                wechat_pay.notify(headers, body + b" ")
