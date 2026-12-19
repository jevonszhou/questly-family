"""Exercise real P-256 signatures against an isolated replica set."""
import base64
import os
import re
import secrets
import unittest
from datetime import timedelta

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from werkzeug.security import generate_password_hash

from app.db import family_db, registry
from app.families import create_family, token_key
from app.models import now
from test_multifamily import HOST, PASSWORD, app_for_test


@unittest.skipUnless(os.getenv("QUESTLY_TEST_MONGO_URI"), "Needs isolated replica set")
class BiometricTest(unittest.TestCase):
    def setUp(self):
        self.app = app_for_test()
        self.device = secrets.token_hex(32)
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.ctx = self.app.app_context()
        self.ctx.push()
        self.root = registry()
        self.account = self.root.accounts.insert_one({"username": "lin", "status": "active",
                                                       "password_hash": generate_password_hash(PASSWORD)}).inserted_id
        self.fid = create_family(self.account, "Sun", "Asia/Shanghai", "Lin", "904321")
        self.uid = str(self.root.memberships.find_one({"account_id": self.account})["user_id"])
        self.client = self.conventional()

    def tearDown(self):
        mongo = self.app.extensions["mongo_client"]
        prefix = self.app.config["MONGO_DB"]
        for name in mongo.list_database_names():
            if name == prefix or name.startswith(prefix + "_"):
                mongo.drop_database(name)
        self.ctx.pop()
        mongo.close()

    def csrf(self, client, path):
        body = client.get(path, base_url=HOST).get_data(as_text=True)
        return re.search('name="_csrf" value="([^"]+)"', body)[1]

    def conventional(self):
        c = self.app.test_client()
        for path, data in [("/login", dict(identity="lin", password=PASSWORD)),
                           ("/hi/" + self.uid, dict(pin="904321"))]:
            r = c.post(path, base_url=HOST, data={**data, "_csrf": self.csrf(c, path)})
            self.assertEqual(r.status_code, 302)
        self.csrf(c, "/parent/account")
        return c

    def api(self, path, client=None, expect=200, **data):
        client = client or self.client
        with client.session_transaction(base_url=HOST) as s:
            csrf = s["_csrf"]
        r = client.post("/biometric/" + path, base_url=HOST, json={"device": self.device, **data},
                        headers={"Origin": HOST, "X-CSRF-Token": csrf})
        self.assertEqual(r.status_code, expect, (path, r.get_data(as_text=True)[:140]))
        return r.get_json(silent=True)

    def start(self, action="bind", method="fingerprint", client=None, **data):
        info = self.api("status", client)
        body = dict(method=method, action=action, personal="yes", password=PASSWORD, pin="904321",
                    uid=self.uid, id=info.get("id", ""), revision=info.get("revision", ""))
        return self.api("challenge", client, **{**body, **data})

    def proof(self, nonce, key=None):
        key = key or self.key
        der = key.public_key().public_bytes(serialization.Encoding.DER,
                                             serialization.PublicFormat.SubjectPublicKeyInfo)
        sig = key.sign(("Questly/v1/" + nonce).encode(), ec.ECDSA(hashes.SHA256()))
        return dict(nonce=nonce, publicKey=base64.b64encode(der).decode(), signature=base64.b64encode(sig).decode())

    def run_flow(self, action="bind", **data):
        challenge = self.start(action, **data)
        return self.api("finish", data.get("client"), **self.proof(challenge["nonce"]))

    def guest(self):
        c = self.app.test_client()
        self.csrf(c, "/login")
        return c

    def test_account_views_separate_device_management_and_native_enrollment(self):
        def screen(view, native=False):
            headers = {"User-Agent": "QuestlyHarmony/1.0.28 QuestlyBiometric"} if native else {}
            return self.client.get("/parent/account?view=" + view, base_url=HOST,
                                   headers=headers).get_data(as_text=True)

        self.assertNotIn("data-bio-methods", screen("overview", True))
        self.assertIn('href="/parent/account?view=devices"', screen("biometric"))
        self.assertNotIn("data-bio-methods", screen("biometric"))
        self.assertIn("data-bio-methods", screen("biometric", True))
        self.assertIn('data-bio-parent', screen("biometric", True))
        self.assertNotIn("data-bio-bind", screen("devices"))
        for method in ("fingerprint", "face"):
            html = screen(method, True)
            self.assertIn('data-view="' + method + '"', html)
            self.assertIn("data-bio-bind", html)
            self.assertNotIn("data-bio-devices", html)

    def test_parent_pin_device_key_occupies_the_slot_before_zero(self):
        self.client.post("/switch", base_url=HOST, data={"_csrf": self.csrf(self.client, "/parent/")})
        path = "/hi/" + self.uid
        browser = self.client.get(path, base_url=HOST).get_data(as_text=True)
        self.assertNotIn("data-bio-unlock", browser)
        headers = {"User-Agent": "QuestlyHarmony/1.0.28 QuestlyBiometric"}
        mobile = self.client.get(path, base_url=HOST, headers=headers).get_data(as_text=True)
        for html in (browser, mobile):
            self.assertIn('href="/who" aria-label=', html)
            self.assertNotIn("family-back", html)
            self.assertIn('data-key="clear" disabled', html)
            self.assertIn('data-key="backspace" disabled', html)
            self.assertEqual(re.findall(r'data-key="([^"]+)"', html),
                             [*'123456789', 'clear', '0', 'backspace'])
        keys = mobile.split('class="pinpad__keys"', 1)[1]
        self.assertIn(f'data-bio-unlock="{self.uid}" hidden', keys)
        self.assertLess(keys.index('data-key="9"'), keys.index("data-bio-unlock"))
        self.assertLess(keys.index("data-bio-unlock"), keys.index('data-key="clear"'))

    def test_scope_and_switch(self):
        self.run_flow()
        c = self.guest()
        self.start("direct", client=c, expect=409)
        self.assertEqual(self.run_flow("login", client=c)["next"], "/who")
        self.assertNotEqual(c.get("/parent/", base_url=HOST).status_code, 200)
        self.run_flow("enable")
        self.csrf(c, "/who")
        self.start("unlock", client=c, uid="bad", expect=403)
        self.assertEqual(self.run_flow("unlock", client=c)["next"], "/parent/")
        self.assertEqual(c.get("/parent/", base_url=HOST).status_code, 200)
        c.post("/switch", base_url=HOST, data={"_csrf": self.csrf(c, "/parent/")})
        self.assertNotEqual(c.get("/parent/", base_url=HOST).status_code, 200)
        second = self.guest()
        self.assertEqual(self.run_flow("direct", client=second)["next"], "/parent/")
        self.assertEqual(second.get("/parent/", base_url=HOST).status_code, 200)

    def test_authz_credentials_csrf_origin(self):
        self.start(personal="no", expect=400)
        self.start(pin="1234", expect=403)
        self.start(password="wrong", expect=403)
        self.start(client=self.guest(), expect=403)
        self.api("devices", self.guest(), expect=403)
        resp = self.client.post("/biometric/status", json={}, base_url=HOST)
        self.assertEqual(resp.status_code, 400)
        resp = self.client.post("/biometric/status", json={}, base_url=HOST,
                                headers={"X-CSRF-Token": self.csrf(self.client, "/parent/account"),
                                         "Origin": "https://other.test"})
        self.assertEqual(resp.status_code, 403)

    def test_external_port_is_required_on_origin_but_proxy_can_strip_it_from_host(self):
        external = HOST + ":8000"
        self.app.config["PUBLIC_ORIGIN"] = external
        token = self.csrf(self.client, "/parent/account")
        for upstream, origin, expected in (
            (HOST, external, 200),
            (external, external, 200),
            (HOST, HOST, 403),
            (HOST, HOST + ":8001", 403),
            (HOST + ":8001", external, 403),
        ):
            with self.subTest(upstream=upstream, origin=origin):
                response = self.client.post(
                    "/biometric/status", base_url=upstream, json={"device": self.device},
                    headers={"X-CSRF-Token": token, "Origin": origin},
                )
                self.assertEqual(response.status_code, expected)

    def test_session_expiry_replay_and_bad_signature(self):
        self.run_flow()
        c = self.guest()
        nonce = self.start("login", client=c)["nonce"]
        self.api("finish", self.guest(), expect=409, **self.proof(nonce))
        self.api("finish", c, expect=403, **self.proof(nonce, ec.generate_private_key(ec.SECP256R1())))
        self.api("finish", c, expect=409, **self.proof(nonce))
        nonce = self.start("login", client=c)["nonce"]
        self.root.capabilities.update_one({"_id": token_key(nonce)},
                                          {"$set": {"expires_at": now() - timedelta(minutes=1)}})
        self.api("finish", c, expect=409, **self.proof(nonce))
        self.assertEqual(self.api("devices")["devices"][0]["methods"], ["fingerprint"])

    def test_pin_and_password_changes(self):
        self.run_flow()
        self.run_flow("enable")
        c = self.guest()
        nonce = self.start("direct", client=c)["nonce"]
        family_db(self.fid).users.update_one({"name": "Lin"}, {"$inc": {"auth_version": 1}})
        self.api("finish", c, expect=409, **self.proof(nonce))
        self.assertIsNone(self.api("status", c)["target"])
        self.assertNotIn("grant", self.root.biometric_devices.find_one())
        self.client = self.conventional()
        self.run_flow("enable")
        self.assertEqual(self.api("status", c)["target"]["uid"], self.uid)
        self.root.accounts.update_one({"_id": self.account}, {"$inc": {"auth_version": 1}})
        self.assertTrue(self.api("status", c)["clear"])

    def test_remove_ends_bound_sessions_only(self):
        self.run_flow()
        remote = self.conventional()
        device_id = self.api("devices", remote)["devices"][0]["id"]
        nonce = self.start("enable")["nonce"]
        self.api("remove", remote, id=device_id, password="wrong", expect=403)
        self.assertFalse(self.api("remove", remote, id=device_id, password=PASSWORD)["logout"])
        self.assertEqual(self.api("devices", remote)["devices"], [])
        self.assertNotEqual(self.client.get("/parent/", base_url=HOST).status_code, 200)
        self.api("finish", expect=409, **self.proof(nonce))

    def test_two_methods_and_disable(self):
        self.run_flow()
        self.run_flow("enable")
        self.start(method="face", expect=409)
        self.run_flow(method="face", extend="yes")
        for method in ("parent", "fingerprint", "face"):
            row = self.api("status")
            self.api("disable", id=row["id"], revision=row["revision"], method=method)
            self.assertFalse(self.api("status").get("target"))
        self.assertTrue(self.api("status")["clear"])
        self.assertEqual(self.client.get("/parent/", base_url=HOST).status_code, 200)

    def test_cross_account_access_and_inactive_member(self):
        self.run_flow()
        self.run_flow("enable")
        own = self.api("status")
        other_id = self.root.accounts.insert_one({"username": "other", "status": "active",
                                                 "password_hash": generate_password_hash(PASSWORD)}).inserted_id
        other_family = create_family(other_id, "Moon", "Asia/Shanghai", "Other", "904321")
        other = self.app.test_client()
        token = secrets.token_urlsafe(32)
        uid = self.root.memberships.find_one({"account_id": other_id})["user_id"]
        self.root.account_sessions.insert_one({
            "_id": token_key(token), "account_id": other_id, "family_id": other_family, "uid": uid,
            "auth_version": 0, "expires_at": now() + timedelta(hours=1),
        })
        with other.session_transaction(base_url=HOST) as s:
            s.update(account_session=token, _csrf=secrets.token_urlsafe(32))
        self.assertEqual(self.api("status", other), {"foreign": True})
        self.assertEqual(self.api("devices", other)["devices"], [])
        self.api("remove", other, id=own["id"], password=PASSWORD, expect=404)
        self.api("disable", other, id=own["id"], revision=own["revision"], method="parent", expect=403)
        c = self.guest()
        nonce = self.start("direct", client=c)["nonce"]
        family_db(self.fid).users.update_one({"name": "Lin"}, {"$set": {"status": "inactive"}})
        self.api("finish", c, expect=409, **self.proof(nonce))
        self.assertIsNone(self.api("status", c)["target"])

    def test_device_revocation_while_authenticating(self):
        self.run_flow()
        self.run_flow("enable")
        c = self.guest()
        proof = self.proof(self.start("direct", client=c)["nonce"])
        device_id = self.api("status")["id"]
        self.api("remove", id=device_id, password=PASSWORD)
        self.api("finish", c, expect=409, **proof)
        self.assertTrue(self.api("status", c)["clear"])

    def test_scoped_to_device_and_original_method(self):
        self.run_flow()
        c = self.guest()
        proof = self.proof(self.start("login", client=c)["nonce"])
        self.api("finish", c, expect=409, device=secrets.token_hex(32), **proof)
        self.start("login", method="face", client=c, expect=409)
        self.assertEqual(self.api("finish", c, **proof)["next"], "/who")

    def test_logout(self):
        self.run_flow()
        self.client.post("/logout", base_url=HOST, data={"_csrf": self.csrf(self.client, "/parent/account")})
        self.assertTrue(self.api("status", self.guest())["clear"])
