import re
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest.mock import Mock

from werkzeug.security import generate_password_hash

import test_multifamily as legacy
from app.db import registry
from app.models import now


PATH = "/forgot-password"
EMAIL = "verified@example.test"
NEW = "new-test-password"


@unittest.skipUnless(legacy.URI, "Set QUESTLY_TEST_MONGO_URI to a disposable MongoDB replica set")
class PasswordResetTests(unittest.TestCase):
    get = legacy.MultiFamilyTests.get
    post = legacy.MultiFamilyTests.post
    tearDown = legacy.MultiFamilyTests.tearDown

    def setUp(self):
        self.app = legacy.app_for_test()
        self.web = self.app.test_client()
        self.mail = []
        self.app.config.update(CONTACT_SENDER=self.mail.append)
        with self.app.app_context():
            self.db = registry()
            self.owner = self.db.accounts.insert_one({
                "username": "parent", "email": EMAIL, "email_verified_at": now(),
                "password_hash": generate_password_hash(legacy.PASSWORD),
            }).inserted_id

    def send(self, email=EMAIL, client=None):
        client = client or self.web
        page = self.get(client, PATH).get_data(as_text=True)
        token = re.search(r'name="_csrf" value="([^"]+)"', page)[1]
        with client.post(PATH, base_url=legacy.HOST, headers={"Accept": "application/json"},
                         data={"action": "send-code", "email": email, "_csrf": token}) as result:
            return result.status_code, result.get_json()

    def change(self, code, client=None, email=EMAIL, confirm=NEW):
        return self.post(client or self.web, PATH, PATH, code=code, password=NEW,
                         confirm_password=confirm, email=email)

    def test_recovery_requires_fresh_login_and_revokes_existing_sessions(self):
        device = self.app.test_client()
        self.assertEqual(self.post(device, "/login", "/login", identity=EMAIL,
                                   password=legacy.PASSWORD).location, "/who")
        self.assertEqual(self.send(EMAIL.upper())[0], 200)
        code = self.mail[0]["code"]
        self.assertEqual(self.mail[0]["purpose"], "password-reset")
        self.assertRegex(code, r"^[0-9]{6}$")
        self.assertNotIn("code", self.db.verification_challenges.find_one({}))
        self.assertEqual(self.change(code, confirm="other-password").status_code, 400)
        self.assertEqual(self.change(code, email="other@example.test").status_code, 400)
        self.assertEqual(self.change(code, client=self.app.test_client()).status_code, 400)
        self.assertEqual(self.db.account_sessions.count_documents({"account_id": self.owner}), 1)
        self.assertEqual(self.change(code).location, "/login")
        self.assertEqual(self.db.account_sessions.count_documents({"account_id": self.owner}), 0)
        self.assertEqual(self.get(device, "/who").location, "/login")
        self.assertEqual(self.change(code).status_code, 400)
        self.assertIsNone(self.post(self.web, "/login", "/login", identity=EMAIL, password=legacy.PASSWORD).location)
        self.assertEqual(self.post(self.web, "/login", "/login", identity=EMAIL, password=NEW).location, "/who")

    def test_generic_responses_and_eligibility(self):
        expected = self.send()
        self.assertEqual(expected[0], 200)
        self.assertEqual(expected, self.send("unknown@example.test"))
        for i, fields in enumerate([{"email_verified_at": None}, {"email_activation_pending": True},
                                    {"status": "disabled"}, {"password_hash": None}]):
            email = f"other{i}@example.test"
            self.db.accounts.insert_one({"email": email, "email_verified_at": now(),
                                         "password_hash": "unused", **fields})
            self.assertEqual(expected, self.send(email))
        self.assertEqual(len(self.mail), 1)
        self.assertEqual(self.db.verification_challenges.count_documents({"purpose": "password-reset"}), 0)

    def test_limits_resend_expiry_and_delivery_failure(self):
        self.send()
        first = self.db.verification_challenges.find_one({})
        self.send()
        self.assertIsNone(self.db.verification_challenges.find_one({"_id": first["_id"]}))
        self.db.verification_challenges.update_one({}, {"$set": {"expires_at": now() - timedelta(minutes=1)}})
        self.assertEqual(self.change(self.mail[-1]["code"]).status_code, 400)
        self.app.config["CONTACT_SENDER"] = Mock(side_effect=OSError("delivery refused"))
        with self.assertLogs(self.app.logger, level="WARNING"):
            self.assertEqual(self.send()[0], 200)
        self.assertIsNone(self.db.verification_challenges.find_one({"purpose": "password-reset"}))
        self.assertEqual(self.send()[0], 429)

    def test_stale_account_wrong_guesses_and_registration_code(self):
        self.send()
        code = self.mail[-1]["code"]
        wrong = "000000" if code != "000000" else "999999"
        for _ in range(6):
            self.assertEqual(self.change(wrong).status_code, 400)
        self.assertEqual(self.change(code).status_code, 400)
        self.send()
        self.db.accounts.update_one({"_id": self.owner}, {"$inc": {"auth_version": 1}})
        self.assertEqual(self.change(self.mail[-1]["code"]).status_code, 400)
        self.send()
        self.db.accounts.update_one({"_id": self.owner}, {"$set": {"status": "disabled"}})
        self.assertEqual(self.change(self.mail[-1]["code"]).status_code, 400)
        self.post(self.web, "/register", "/register", email="new@example.test", action="send-code")
        self.assertEqual(self.mail[-1]["purpose"], "registration")
        self.assertEqual(self.change(self.mail[-1]["code"], email="new@example.test").status_code, 400)

    def test_two_devices_only_one_password_change(self):
        devices = [self.web, self.app.test_client()]
        for client in devices:
            self.send(client=client)
        with ThreadPoolExecutor(max_workers=2) as workers:
            results = [workers.submit(self.change, mail["code"], client) for client, mail in zip(devices, self.mail)]
        self.assertCountEqual([r.result().status_code for r in results], [302, 400])
        self.assertEqual(self.db.accounts.find_one({"_id": self.owner})["auth_version"], 1)

    def test_disabled_delivery_and_csrf(self):
        self.assertEqual(self.web.post(PATH, base_url=legacy.HOST, data={"action": "send-code",
                                                                        "email": EMAIL}).status_code, 400)
        self.app.config.update(CONTACT_SENDER=None, EMAIL_DELIVERY_URL="", EMAIL_SMTP_HOST="")
        self.assertEqual(self.send()[0], 503)
        self.assertIn('value="send-code" formnovalidate disabled', self.get(self.web, PATH).get_data(as_text=True))
        self.assertFalse(self.mail)
