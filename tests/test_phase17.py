"""Operations and managed-parent invitations against the disposable test replica."""
import re
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest.mock import patch

from werkzeug.security import generate_password_hash

import test_multifamily as legacy
from app import billing
from app.db import family_db, registry
from app.families import create_family, issue_invitation, join_family, pin_fields, token_key
from app.models import now, verify_member_pin


@unittest.skipUnless(legacy.URI, "Set QUESTLY_TEST_MONGO_URI to a disposable MongoDB replica set")
class Phase17Tests(unittest.TestCase):
    setUp = legacy.MultiFamilyTests.setUp
    tearDown = legacy.MultiFamilyTests.tearDown
    get = legacy.MultiFamilyTests.get
    post = legacy.MultiFamilyTests.post
    unlock = legacy.MultiFamilyTests.unlock

    def operator(self, role="admin"):
        self.app.config.update(OPS_PASSWORD_HASH=generate_password_hash("test-only"), OPS_ROLE=role,
                               OPS_TOTP_SECRET="test-only")
        client = self.app.test_client()
        with patch("app.views.ops._totp_step", return_value={"support": 1, "billing": 2, "admin": 3}[role]):
            response = self.post(client, "/ops/login", "/ops/login", password="test-only", code="123456")
        self.assertEqual(response.location, "/ops")
        return client

    def family(self):
        with self.app.app_context():
            root = registry()
            self.owner = root.accounts.insert_one({"username": "owner"}).inserted_id
            self.fid = create_family(self.owner, "原家庭", "Asia/Shanghai", "原家长", "8901")
            self.uid = root.memberships.find_one({"account_id": self.owner})["user_id"]
            self.managed = family_db(self.fid).users.insert_one({
                "name": "原成员", "avatar": "🐼", "role": "parent", "managed_parent": True,
                "status": "active", **pin_fields("4567"),
            }).inserted_id
            self.other = root.accounts.insert_one({"username": "receiver"}).inserted_id

    def signed_in(self, account_id):
        client = self.app.test_client()
        with client.session_transaction(base_url=legacy.HOST) as session:
            secret = session["account_session"] = str(account_id)
        with self.app.app_context():
            registry().account_sessions.insert_one({
                "_id": token_key(secret), "account_id": account_id, "account_auth_version": 0,
                "verified_at": now(), "expires_at": now() + timedelta(days=1),
            })
        return client

    def test_ops_roles_and_channel_gates(self):
        self.family()
        for role, denied in (("support", ("membership", "configuration", "audit", "refunds")),
                             ("billing", ("accounts", "invitations", "audit", "configuration"))):
            client = self.operator(role)
            dashboard = self.get(client, "/ops").get_data(as_text=True)
            for tab in denied:
                self.assertNotIn('href="/ops?section=' + tab + '"', dashboard)
                self.assertEqual(self.get(client, "/ops?section=" + tab).status_code, 403)
            self.assertEqual(self.post(client, "/ops/configuration", "/ops", feature="family_invites",
                                       enabled="no", reason="拒绝").status_code, 403)
        admin = self.operator()
        self.app.config.update(WECHAT_WEB_ID="sample", WECHAT_WEB_SECRET="secret-not-in-page",
                               WECHAT_PLATFORM_NAMESPACE="test", CONTACT_SENDER=None)
        self.post(admin, "/ops/configuration", "/ops", feature="wechat_login", enabled="no", reason="暂停")
        page = self.get(admin, "/ops?section=configuration").get_data(as_text=True)
        self.assertNotIn("secret-not-in-page", page)
        self.assertRegex(page, r"微信登录 · 网页</th><td>已配置</td><td>[^<]*<span[^>]*>已暂停")
        self.assertIn("短信登录</th><td>未配置", page)
        self.assertIn("华为账号 · 鸿蒙</th><td>已配置", page)
        for tab in ("overview", "families", "accounts", "invitations", "audit", "membership", "refunds"):
            page = self.get(admin, "/ops?section=" + tab)
            self.assertEqual(page.status_code, 200)
            self.assertIn("preview-bottom", page.get_data(as_text=True))
            self.assertNotIn("家庭导航", page.get_data(as_text=True))

    def test_price_versions_and_purchasable_list_agree(self):
        client = self.operator()
        payload = dict(plan="month", name="月度", amount="500", days="30", reason="定价")
        for state in ("yes", "no"):
            self.assertEqual(self.post(client, "/ops/prices", "/ops", **payload, active=state).status_code, 302)
        with self.app.app_context():
            root = registry()
            self.assertFalse(billing.effective_prices())
            future = dict(plan="month", name="新月度", online=True, active=True, amount=800,
                          effective_at=now()+timedelta(days=1), days=30)
            root.membership_prices.insert_one(future.copy())
            root.membership_prices.insert_one({**future, "plan": "hidden", "online": False})
            self.assertCountEqual([p["status"] for p in billing.price_history()],
                                  ["下架", "已替代", "待上架", "未发布"])
            with patch("app.billing.now", return_value=now()+timedelta(days=2)):
                self.assertEqual([p["amount"] for p in billing.effective_prices()], [800])
                self.assertEqual(sum(p["status"] == "上架" for p in billing.price_history()), 1)
        html = self.get(client, "/ops?section=membership").get_data(as_text=True)
        for state in ("下架", "已替代", "待上架", "未发布"):
            self.assertIn(f'data-status="{state}"', html)
        self.assertNotIn('data-status="上架"', html)

    def test_invite_policy_history_and_status_filters(self):
        self.family()
        client = self.operator()
        with self.app.app_context():
            old = issue_invitation(self.fid, self.owner)
        fields = dict(feature="family_invites", enabled="yes", reason="调整时间", section="configuration")
        for hours in ("0", "721", "-1", "24.2", "abc"):
            self.assertEqual(self.post(client, "/ops/configuration", "/ops", **fields, hours=hours).status_code, 400)
        self.assertEqual(self.post(client, "/ops/configuration", "/ops", **fields, hours="8").location,
                         "/ops?section=configuration")
        with self.app.app_context():
            root = registry()
            self.assertEqual(root.ops_audit_logs.count_documents({"action": "feature:yes:8h"}), 1)
            new = issue_invitation(self.fid, self.owner)
            for code, hours in ((old, 72), (new, 8)):
                row = root.family_invitations.find_one({"_id": token_key(code)})
                self.assertEqual(row["expires_at"] - row["issued_at"], timedelta(hours=hours))
            root.family_invitations.update_one({"_id": token_key(old)}, {"$set": {"expires_at": now()}})
            for state in ("used", "revoked"):
                key = issue_invitation(self.fid, self.owner)
                root.family_invitations.update_one({"_id": token_key(key)}, {"$set": {"status": state}})
        for state, label in (("open", "待使用"), ("used", "已使用"), ("expired", "已过期"), ("revoked", "已撤销")):
            html = self.get(client, f"/ops?section=invitations&state={state}&family={self.fid}").get_data(as_text=True)
            self.assertEqual(html.count('data-status="'), 1)
            self.assertIn(f'data-status="{label}"', html)
            self.assertNotIn(new, html)
            self.assertNotIn(token_key(new), html)
        self.assertEqual(self.get(client, "/ops?section=invitations&state=invalid").status_code, 400)
        self.post(client, "/ops/configuration", "/ops", feature="family_invites", enabled="no", reason="暂停")
        with self.app.app_context(), self.assertRaises(ValueError):
            join_family(self.other, new, "来宾", "1234")

    def test_claim_keeps_user_id_requires_original_pin_and_ends_old_sessions(self):
        self.family()
        self.app.config["MODERN_UI_FAMILIES"] = {str(self.fid)}
        owner = self.signed_in(self.owner)
        other = self.signed_in(self.other)
        self.unlock(owner, self.uid, "8901")
        path = "/parent/family"
        page = self.get(owner, path).get_data(as_text=True)
        self.assertIn("关联账号", page)
        issued = self.post(owner, path, path, action="link_parent", parent_id=str(self.managed))
        code = re.search(r"<code>([^<]+)</code>", issued.get_data(as_text=True))[1]
        preview = self.post(other, "/who/join", "/who", code=code).get_data(as_text=True)
        self.assertIn("原成员", preview)
        self.assertIn('name="old_pin"', preview)
        self.assertNotIn('name="display_name"', preview)
        for args in (dict(display_name="绕过"), dict(old_pin="1111")):
            self.post(other, "/who/join", "/who", code=code, pin="7890", confirm="yes", **args)
        with self.app.app_context():
            root = registry()
            self.assertEqual(root.family_invitations.find_one({"_id": token_key(code)})["status"], "open")
            self.assertIsNone(root.memberships.find_one({"account_id": self.other}))
            root.account_sessions.insert_one({"_id":"old-device", "family_id":self.fid, "uid":self.managed})
        self.post(other, "/who/join", "/who", code=code, pin="7890", old_pin="4567", confirm="yes")
        with self.app.app_context():
            root = registry()
            user = family_db(self.fid).users.find_one({"_id":self.managed})
            self.assertEqual(user["name"], "原成员")
            self.assertEqual(user["avatar"], "🐼")
            self.assertFalse(user.get("managed_parent"))
            self.assertTrue(verify_member_pin(user, "7890"))
            self.assertFalse(verify_member_pin(user, "4567"))
            self.assertNotIn("uid", root.account_sessions.find_one({"_id":"old-device"}))
            self.assertEqual(root.memberships.find_one({"account_id":self.other})["user_id"], self.managed)
            self.assertEqual(family_db(self.fid).users.count_documents({"role":"parent"}), 2)
        self.assertEqual(self.unlock(other, self.managed, "7890").location, "/parent/")
        self.assertNotIn("关联账号", self.get(owner, path).get_data(as_text=True))
        self.assertEqual(self.post(owner, f"{path}/parents/{self.managed}", path,
                                   action="pin", pin="5555").status_code, 404)

    def test_only_current_managed_parent_can_be_claimed_once(self):
        self.family()
        with self.app.app_context():
            root = registry()
            stranger = root.accounts.insert_one({"username":"other"}).inserted_id
            foreign = root.accounts.insert_one({"username":"another"}).inserted_id
            family = create_family(foreign, "其他家庭", "Asia/Shanghai", "家长", "9201")
            with self.assertRaises(ValueError):
                issue_invitation(family, foreign, parent_id=self.managed)
            with self.assertRaises(ValueError):
                issue_invitation(self.fid, self.owner, parent_id=self.uid)
            old = issue_invitation(self.fid, self.owner, parent_id=self.managed)
            code = issue_invitation(self.fid, self.owner, parent_id=self.managed)
            with self.assertRaises(ValueError):
                join_family(self.other, old, "", "2222", old_pin="4567")
            with self.assertRaises(ValueError):
                join_family(foreign, code, "", "2222", old_pin="4567")

        def claim(account_id):
            with self.app.app_context():
                try:
                    join_family(account_id, code, "", "2222", old_pin="4567")
                    return True
                except ValueError:
                    return False
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sum(pool.map(claim, (stranger, self.other))), 1)
        with self.app.app_context():
            self.assertEqual(registry().memberships.count_documents({"family_id": self.fid, "user_id": self.managed}), 1)

    def test_parent_pin_reset_revokes_invitation_and_prevents_stale_join(self):
        self.family()
        owner = self.signed_in(self.owner)
        self.unlock(owner, self.uid, "8901")
        with self.app.app_context():
            code = issue_invitation(self.fid, self.owner, parent_id=self.managed)
        self.post(owner, f"/parent/family/parents/{self.managed}", "/parent/account", action="pin", pin="1122")
        with self.app.app_context():
            self.assertEqual(registry().family_invitations.find_one({"_id": token_key(code)})["status"], "revoked")
            with self.assertRaises(ValueError):
                join_family(self.other, code, "", "6789", old_pin="1122")
            self.assertFalse(registry().memberships.find_one({"account_id": self.other}))

    def test_repeated_incorrect_pins_do_not_consume_the_invitation(self):
        self.family()
        client = self.signed_in(self.other)
        with self.app.app_context():
            code = issue_invitation(self.fid, self.owner, parent_id=self.managed)
        for _ in range(5):
            self.assertEqual(self.post(client, "/who/join", "/who", code=code, confirm="yes",
                                       pin="1111", old_pin="0000").status_code, 302)
        self.assertEqual(self.post(client, "/who/join", "/who", code=code, confirm="yes",
                                   pin="1111", old_pin="4567").status_code, 429)
        with self.app.app_context():
            self.assertEqual(registry().family_invitations.find_one({"_id": token_key(code)})["status"], "open")
            self.assertFalse(registry().memberships.find_one({"account_id": self.other}))
