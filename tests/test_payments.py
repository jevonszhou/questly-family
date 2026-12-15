"""Offline Native checkout and refund recovery on an isolated replica set."""
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from io import BytesIO
from urllib.error import HTTPError
from unittest.mock import Mock, patch

from bson import ObjectId

import test_multifamily as legacy
import test_phase17 as ops
import test_upgrade as upgrade
from app import billing, wechat_pay
from app.db import registry
from app.families import create_family, issue_invitation, join_family, leave_family
from app.models import now


@unittest.skipUnless(legacy.URI, "Use a disposable MongoDB replica set")
class PaymentTests(unittest.TestCase):
    get = legacy.MultiFamilyTests.get
    post = legacy.MultiFamilyTests.post
    unlock = legacy.MultiFamilyTests.unlock
    sms = upgrade.UpgradeTests.sms
    operator = ops.Phase17Tests.operator
    tearDown = legacy.MultiFamilyTests.tearDown

    def setUp(self):
        upgrade.UpgradeTests.setUp(self)
        self.channel = Mock()
        self.channel.enabled.return_value = True
        self.channel.setting.side_effect = {"MERCHANT_ID": "m", "APP_ID": "app"}.__getitem__
        self.channel.create_order.return_value = "weixin://wxpay/fixture"
        self.app.config["PAYMENT_GATEWAY"] = self.channel
        self.payer, self.family = ObjectId(), ObjectId()
        with self.app.app_context():
            self.db = registry()
            self.price = self.db.membership_prices.insert_one({
                "plan": "month", "name": "月度会员", "amount": 900, "currency": "CNY",
                "days": 30, "effective_at": now(), "active": True, "online": True}).inserted_id

    def order(self, key="first"):
        return billing.place_order(self.payer, self.family, self.price, key)

    def fresh(self, order):
        return self.db.payment_orders.find_one({"_id": order["_id"]})

    def payment(self, order):
        return {"out_trade_no": order["_id"], "trade_state": "SUCCESS", "transaction_id": "tx" + order["_id"],
                "success_time": now().isoformat(), "mchid": "m", "appid": "app",
                "amount": {"total": order["amount"], "currency": "CNY"}}

    def refund_result(self, order, status):
        return {"out_trade_no": order["_id"], "out_refund_no": order["_id"],
                "transaction_id": order["transaction_id"], "refund_status": status,
                "amount": {"total": 900, "refund": 900, "currency": "CNY"}}

    def test_checkout_rejects_overrides_and_preserves_pending_on_pause(self):
        self.sms(self.web, "13800138086")
        with self.app.app_context():
            owner = self.db.accounts.find_one()["_id"]
            create_family(owner, "家庭", "Asia/Shanghai", "家长", "8899")
            member = self.db.memberships.find_one()
        self.unlock(self.web, member["user_id"], "8899")
        url = "/membership/orders"
        fields = {"price_id": str(self.price), "idempotency_key": "a" * 32}
        for overrides in ({"family_id": str(ObjectId())}, {"amount": "1"}, {"price_id": ["x", str(self.price)]}):
            self.assertEqual(self.post(self.web, url, "/membership", **{**fields, **overrides}).status_code, 400)
        self.assertEqual(self.db.payment_orders.count_documents({}), 0)
        path = self.post(self.web, url, "/membership", **fields).location
        self.assertEqual(self.post(self.web, url, "/membership", **fields).location, path)
        self.assertIn("取消订单", self.get(self.web, path).get_data(as_text=True))
        self.db.feature_policies.insert_one({"_id": "new_orders", "enabled": False})
        self.assertEqual(self.post(self.web, url, "/membership", **fields).status_code, 503)
        self.assertIn("<svg", self.post(self.web, path + "/qr", path).get_data(as_text=True))
        self.channel.query_order.return_value = self.payment(self.db.payment_orders.find_one())
        self.post(self.web, path + "/cancel", path)
        self.assertIn("已支付", self.get(self.web, path).get_data(as_text=True))
        self.assertEqual(self.post(self.web, path + "/refund", path, reason="退费", amount=1).status_code, 400)
        self.assertEqual(self.db.refunds.count_documents({}), 0)
        self.db.feature_policies.delete_one({"_id": "new_orders"})
        self.assertIn("微信支付续费", self.get(self.web, "/membership").get_data(as_text=True))

    def test_unissued_cancel_and_parallel_qr(self):
        with self.app.app_context():
            first = self.order()
            billing.sync_order(first, cancel=True)
            self.assertIsNone(billing.order_qr(first))
            self.assertEqual(self.fresh(first)["status"], "closed")
            self.channel.query_order.assert_not_called()
            second = self.order("second")

        def click(_):
            with self.app.app_context():
                return billing.order_qr(second)

        with ThreadPoolExecutor(4) as pool:
            codes = list(pool.map(click, range(4)))
        self.assertIn("weixin://wxpay/fixture", codes)
        self.channel.create_order.assert_called_once()

    def test_timeout_recovery_queries_before_retry_and_keeps_reference(self):
        with self.app.app_context():
            order = self.order()
            self.channel.create_order.side_effect = [TimeoutError(), "weixin://wxpay/next"]
            with self.assertRaises(TimeoutError):
                billing.order_qr(order)
            self.assertIsNone(billing.order_qr(order))
            self.channel.query_order.assert_not_called()
            self.db.payment_orders.update_one({}, {"$set": {"qr_started_at": now() - timedelta(minutes=1)}})
            self.channel.query_order.side_effect = [{"trade_state": "NOTPAY"},
                                                    HTTPError("", 404, "missing", None, None)]
            self.assertIsNone(billing.order_qr(order))
            self.assertEqual(billing.order_qr(order), "weixin://wxpay/next")
            for call in self.channel.create_order.call_args_list:
                self.assertEqual(call.args[0]["_id"], order["_id"])
            self.assertEqual(self.db.payment_orders.count_documents({}), 1)

    def test_cancel_and_payment_race_and_recovery_after_restart(self):
        with self.app.app_context():
            order = self.order()
            billing.order_qr(order)
            self.channel.query_order.side_effect = [TimeoutError(), {"trade_state": "NOTPAY"}, self.payment(order)]
            with self.assertRaises(TimeoutError):
                billing.sync_order(order, cancel=True)
            self.assertTrue(self.fresh(order)["cancel_requested_at"])
            self.assertIsNone(billing.order_qr(order))
            self.channel.close_order.side_effect = TimeoutError()
        with self.app.app_context():
            billing.sync_order(order)
            self.assertEqual(self.fresh(order)["status"], "paid")
            billing.sync_order(order, cancel=True)
            self.channel.close_order.assert_called_once()
            self.assertTrue(billing.entitlement_end(self.family))

    def test_conflicting_events_and_external_refund_do_not_grant_access(self):
        with self.app.app_context():
            order = self.order()
            billing.order_qr(order)
            paid = self.payment(order)
            for override in ({"amount": {"total": 900.0, "currency": "CNY"}}, {"mchid": "other"},
                             {"success_time": "2026-12-01"}, {"trade_state": "CLOSED"}):
                with self.assertRaises(ValueError):
                    billing.apply_notification("event", "TRANSACTION.SUCCESS", {**paid, **override})
            self.channel.query_order.return_value = {**paid, "trade_state": "REFUND"}
            with self.assertRaises(ValueError):
                billing.sync_order(order)
            self.assertIsNone(billing.entitlement_end(self.family))
            self.assertEqual(self.db.payment_review.count_documents({}), 1)
            billing.apply_notification("event", "TRANSACTION.SUCCESS", paid)
            other = self.order("other")
            with self.assertRaises(ValueError):
                billing.apply_notification("event", "TRANSACTION.SUCCESS", self.payment(other))
            self.assertEqual(self.fresh(other)["status"], "pending")
            self.assertEqual(self.db.payment_events.count_documents({}), 1)

    def test_two_payers_renew_original_family_and_partial_reversal_keeps_grant(self):
        with self.app.app_context():
            self.payer = self.db.accounts.insert_one({"username": "owner"}).inserted_id
            second = self.db.accounts.insert_one({"username": "other"}).inserted_id
            self.family = create_family(self.payer, "原家庭", "Asia/Shanghai", "一", "8899")
            join_family(second, issue_invitation(self.family, self.payer), "二", "5566")
            first = self.order()
            another = billing.place_order(second, self.family, self.price, "second")
            leave_family(self.payer, self.family)
            new_family = create_family(self.payer, "新家庭", "Asia/Shanghai", "一", "4433")

        def notify(order):
            with self.app.app_context():
                billing.apply_notification(order["_id"], "TRANSACTION.SUCCESS", self.payment(order))

        with ThreadPoolExecutor(2) as pool:
            list(pool.map(notify, [first, another]))
        with self.app.app_context():
            self.assertIsNone(billing.entitlement_end(new_family))
            self.assertAlmostEqual((billing.entitlement_end(self.family) - now()).total_seconds(), 60 * 86400, delta=5)
            grant = now() + timedelta(days=35)
            self.db.family_entitlements.insert_one({"family_id": self.family, "expires_at": grant})
            first = self.fresh(first)
            billing.create_refund(first, "整单")
            data = self.refund_result(first, "SUCCESS")
            with self.assertRaises(ValueError):
                billing.apply_notification("wrong", "REFUND.ABNORMAL", data)
            billing.apply_notification("refund", "REFUND.SUCCESS", data)
            billing.apply_notification("late", "REFUND.ABNORMAL", {**data, "refund_status": "ABNORMAL"})
            self.assertEqual(self.db.refunds.find_one()["status"], "succeeded")
            self.assertFalse(self.fresh(another).get("refunded_at"))
            self.assertAlmostEqual((billing.entitlement_end(self.family) - grant).total_seconds(), 0, delta=1)

    def test_ops_refund_review_never_reissues_and_success_is_audited(self):
        with self.app.app_context():
            order = self.order()
            billing.apply_notification("paid", "TRANSACTION.SUCCESS", self.payment(order))
            order = self.fresh(order)
            refund = billing.create_refund(order, "退款")
            self.db.refunds.update_one({}, {"$set": {"status": "processing", "updated_at": now() - timedelta(minutes=3)}})
            self.channel.query_refund.return_value = self.refund_result(order, "ABNORMAL")
        result = self.app.test_cli_runner().invoke(args=["reconcile-payments"])
        self.assertNotEqual(result.exit_code, 0)
        self.assertEqual(self.db.refunds.find_one()["status"], "failed")
        self.assertEqual(self.db.payment_review.count_documents({}), 1)
        path = "/ops/review/refund/" + refund["_id"]
        page = "/ops?section=refunds&q=" + order["_id"]
        support = self.operator("support")
        self.assertEqual(self.post(support, path, "/ops", reason="核对").status_code, 403)
        operator = self.operator("billing")
        self.assertIn("核对渠道结果", self.get(operator, page).get_data(as_text=True))
        self.channel.query_refund.side_effect = [HTTPError("", 404, "missing", None, None),
                                                 self.refund_result(order, "SUCCESS")]
        self.post(operator, path, page, reason="仅查单")
        self.assertEqual(self.db.payment_review.count_documents({}), 1)
        self.post(operator, path, page, reason="核对结果")
        self.channel.request_refund.assert_not_called()
        self.assertIn("已退款", self.get(operator, page).get_data(as_text=True))
        self.assertTrue(self.fresh(order)["refunded_at"])
        self.assertEqual(self.db.payment_review.count_documents({}), 0)
        self.assertEqual(self.db.ops_audit_logs.count_documents({"action": "recheck:refund"}), 2)

    def test_preflight_and_background_refund_need_no_request_context(self):
        from cryptography.hazmat.primitives import serialization as pem
        from cryptography.hazmat.primitives.asymmetric import rsa

        runner = self.app.test_cli_runner()
        self.app.config.update({"WECHAT_PAY_" + field: "" for field in wechat_pay.SETTINGS})
        self.assertEqual(runner.invoke(args=["payment-check", "--expect", "off"]).exit_code, 0)
        self.app.config.update(PUBLIC_ORIGIN="https://example.test", WECHAT_PAY_APP_ID="app")
        self.assertNotEqual(runner.invoke(args=["payment-check"]).exit_code, 0)
        self.app.config.update(WECHAT_PAY_MERCHANT_ID="m", WECHAT_PAY_CERT_SERIAL="serial",
                               WECHAT_PAY_PRIVATE_KEY_FILE="private.pem", WECHAT_PAY_PUBLIC_KEY_FILE="public.pem",
                               WECHAT_PAY_PUBLIC_KEY_ID="public-key", WECHAT_PAY_API_V3_KEY="x" * 32)
        merchant = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        provider = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        private = merchant.private_bytes(pem.Encoding.PEM, pem.PrivateFormat.PKCS8, pem.NoEncryption())
        public = provider.public_key().public_bytes(pem.Encoding.PEM, pem.PublicFormat.SubjectPublicKeyInfo)
        with patch("app.wechat_pay.Path.read_bytes", side_effect=[private, public, b"bad"]), \
                patch("app.wechat_pay.build_opener") as network:
            result = runner.invoke(args=["payment-check", "--expect", "configured"])
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertNotIn("private.pem", result.output)
            self.assertNotEqual(runner.invoke(args=["payment-check"]).exit_code, 0)
            network.assert_not_called()
        with self.app.app_context(), patch("app.wechat_pay._request") as request:
            order = self.order()
            wechat_pay.request_refund(order, {"_id": order["_id"]})
            self.assertEqual(request.call_args.args[2]["notify_url"], "https://example.test/billing/wechat/notify")
            with self.assertRaises(ValueError):
                wechat_pay.close_order({**order, "mchid": "other"})
            request.assert_called_once()

    def test_gateway_rejects_unsigned_or_wrong_404(self):
        from cryptography.hazmat.primitives.asymmetric import rsa
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        with self.app.app_context(), patch("app.wechat_pay.Path.read_bytes", return_value=b""), \
                patch("cryptography.hazmat.primitives.serialization.load_pem_private_key", return_value=key), \
                patch("app.wechat_pay.build_opener") as opener:
            def failure(code):
                raw = ('{"code":"' + code + '"}').encode()
                return HTTPError("https://provider.test", 404, "unknown", {}, BytesIO(raw))
            opener.return_value.open.side_effect = [failure("RESOURCE_NOT_EXISTS"), failure("OTHER"),
                                                    failure("RESOURCE_NOT_EXISTS")]
            with self.assertRaises(ValueError):
                wechat_pay.query_refund({"_id": "fixture"})
            with patch("app.wechat_pay._verify"):
                with self.assertRaises(ValueError):
                    wechat_pay.query_refund({"_id": "fixture"})
                with self.assertRaises(HTTPError):
                    wechat_pay.query_refund({"_id": "fixture"})
