"""Integration checks against the disposable family database."""
import unittest

from bson import ObjectId

import test_api_v1 as api
import test_multifamily as legacy


@unittest.skipUnless(legacy.URI, "Use a disposable replica set")
class ActionSafety(unittest.TestCase):
    setUp = api.FamilyApiAcceptance.setUp
    tearDown = legacy.MultiFamilyTests.tearDown
    call = api.FamilyApiAcceptance.call
    login = api.FamilyApiAcceptance.login

    def test_inbox_and_result_lookup_are_member_scoped(self):
        p = self.login(self.web)
        kid = self.app.test_client()
        k = self.login(kid, kid=True)
        sibling = self.db.users.insert_one({"name": "Other", "role": "kid"}).inserted_id
        private = self.db.quest_claims.insert_one({"kid_id": sibling, "status": "pending"}).inserted_id
        from app.notify import notify
        notice = notify(self.db, self.child, "quest_approved", "hidden", "hidden", claim_id=private)
        path = "/notifications/"+str(notice["_id"])+"/read"
        self.call(self.web, path, p, {}, status=404)
        self.call(kid, "/me/records/claim/"+str(private), status=404)
        page = self.call(kid, "/notifications").json
        self.assertEqual(page["unread"], 1)
        self.assertNotIn("hidden", str(page))
        self.assertIsNone(page["items"][0]["target_id"])
        for _ in range(2):
            self.assertEqual(self.call(kid, path, k, {}).json["unread"], 0)
        key = "adjustment-20261219"
        lookup = "/operations/adjustment?kid_id="+str(self.child)
        self.assertFalse(self.call(self.web, lookup, key=key).json["recorded"])
        body = {"delta": -7, "reason": "调整"}
        for status in (201, 200):
            receipt = self.call(self.web, "/parent/kids/"+str(self.child)+"/adjustments", p, body, key=key,
                                status=status).json
            self.assertEqual(receipt["points"], 33)
            self.assertEqual(self.call(self.web, lookup, key=key).json["record_id"], receipt["entry"]["id"])
        self.call(kid, lookup, key=key, status=403)
        self.assertFalse(self.call(self.web, "/operations/adjustment?kid_id="+str(sibling), key=key).json["recorded"])
        self.call(kid, "/notifications?before="+str(ObjectId()), status=404)

    def test_setting_changes_are_atomic_and_reject_stale_edits(self):
        p = self.login(self.web)
        kid = self.app.test_client()
        k = self.login(kid, kid=True)
        for path in ("/parent/family", "/parent/points-rules", "/parent/members", "/parent/catalog/quests"):
            self.call(kid, path, status=403)
            self.call(kid, path, k, {}, status=403, method="POST" if "members" in path or "catalog" in path else "PUT")
        rules = self.call(self.web, "/parent/points-rules").json
        edit = dict(rules, max_hp=50, max_manual_delta=5, reason="调整上限")
        self.call(self.web, "/parent/points-rules", p, edit, method="PUT")
        self.call(self.web, "/parent/points-rules", p, edit, method="PUT", status=409)
        self.assertEqual(self.db.audit_logs.count_documents({"action": "points_rules.updated"}), 1)
        pet = self.call(kid, "/pet").json
        self.assertEqual(pet["hp"], 50)
        path = "/parent/kids/"+str(self.child)
        self.call(self.web, path+"/adjustments", p, {"delta": 6, "reason": "test"},
                  key="manual-test-over-limit", status=422)
        adopt = dict(version=pet["version"], reason="更换宠物", name="宝宝", species="dog", action="adopt")
        new = self.call(self.web, path+"/pet", p, adopt, method="PUT").json
        self.assertNotEqual(new["id"], pet["id"])
        self.call(self.web, path+"/pet", p, adopt, method="PUT", status=409)
        data = dict(title="gift", cost=4, stock_mode="fixed", stock=2, reason="上新")
        row = self.call(self.web, "/parent/catalog/rewards", p, data).json
        exchange = "/me/rewards/"+row["id"]+"/redemptions"
        for status in (201, 200):
            self.call(kid, exchange, k, {"quoted_cost": 4}, key="order-retry-0000001", status=status)
        self.assertTrue(self.call(kid, "/operations/redemption", key="order-retry-0000001").json["recorded"])
        self.call(self.web, "/parent/catalog/rewards/"+row["id"], p, dict(data, version=row["version"]),
                  method="PUT", status=409)
        self.assertEqual(self.call(self.web, "/parent/catalog/rewards").json["items"][0]["stock"], 1)
        self.assertEqual(self.call(kid, "/pet").json["hp"], 46)
        self.call(self.web, "/parent/catalog/quests", p, dict(title="demo", points=1, repeat="daily",
                  assigned_to=[str(ObjectId())], times_per_period=1, reason="调整"), status=422)

    def test_parent_access_is_scoped_and_audited_without_secrets(self):
        from app.families import pin_fields
        p = self.login(self.web)
        managed = self.db.users.insert_one(dict(name="阿姨", role="parent", managed_parent=True,
                                                status="active", **pin_fields("8765"))).inserted_id
        invitation = self.root.family_invitations.insert_one(
            dict(_id="test-open", family_id=self.fid, parent_id=managed, status="open")).inserted_id
        other = self.db.users.insert_one(dict(name="访客", role="parent", status="active")).inserted_id
        self.root.memberships.insert_one(dict(family_id=self.fid, user_id=other, account_id=ObjectId(),
                                              status="active", role="parent"))
        people = self.call(self.web, "/parent/members").json["items"]
        versions = {m["id"]: m["version"] for m in people}

        def edit(ident, expected=200, **change):
            return self.call(self.web, "/parent/members/"+str(ident), p,
                             dict(version=versions[str(ident)], reason="家庭成员调整", **change),
                             method="PUT", status=expected).json

        edit(self.parent, 403, status="inactive")
        edit(other, 422, pin="9831")
        saved = edit(managed, pin="9831")
        self.assertTrue(saved["managed_parent"])
        self.assertNotIn("9831", str(saved))
        self.assertEqual(self.root.family_invitations.find_one(invitation)["status"], "revoked")
        edit(managed, 409, pin="7766")
        disabled = edit(other, status="inactive")
        self.assertEqual(disabled["status"], "inactive")
        self.assertIsNone(self.root.memberships.find_one({"family_id": self.fid, "user_id": other}))
        logs = list(self.db.audit_logs.find({"action": {"$in": ["parent.pin.updated", "parent.access.updated"]}}))
        self.assertEqual(len(logs), 2)
        for record in logs:
            self.assertEqual(record["actor_id"], self.parent)
            self.assertEqual(record["family_id"], self.fid)
            self.assertNotIn("pin_hash", str(record))
            self.assertNotIn("9831", str(record))

    def test_native_pilot_is_independent_and_enforced_again_on_write(self):
        p = self.login(self.web)
        target = {str(self.fid)}
        self.app.config.update(NATIVE_NAV_FAMILIES=target, MODERN_UI_FAMILIES=target, PARTIAL_NAVIGATION="harmony")
        path = "/parent/kid/"+str(self.child)
        agent = "QuestlyHarmony/1.0.28 QuestlyNav/1 QuestlyFlow/1"

        def read(ua=agent):
            return self.web.get(path, base_url=legacy.HOST, headers={"User-Agent": ua}).get_data(as_text=True)

        self.assertNotIn("data-flow=", read())
        self.app.config["NATIVE_POINTS_FAMILIES"] = {str(ObjectId())}
        self.assertNotIn("data-flow=", read())
        self.app.config["NATIVE_POINTS_FAMILIES"] = target
        self.assertNotIn("data-flow=", read("QuestlyHarmony/1.0.28 QuestlyNav/1"))
        fallback = self.web.get(path+"?view=web", base_url=legacy.HOST, headers={"User-Agent": agent})
        self.assertEqual(fallback.status_code, 200)
        self.assertNotIn("data-flow=", fallback.get_data(as_text=True))
        html = read()
        binding = html.split('data-flow="points" data-binding="')[1].split('"')[0]
        headers = {"X-Questly-Flow": "points", "X-Questly-Binding": binding,
                   "X-CSRF-Token": p["csrf_token"], "X-Questly-Scope": p["scope"],
                   "Idempotency-Key": "pilot-rollback-001"}
        session = self.web.get(api.API+"/session", base_url=legacy.HOST, headers=headers)
        self.assertEqual(session.headers["X-Questly-Flow-Binding"], binding)
        self.app.config["NATIVE_POINTS_FAMILIES"] = set()
        response = self.web.post(api.API+"/parent/kids/"+str(self.child)+"/adjustments", base_url=legacy.HOST,
                                 headers=headers, json={"reason": "过期页面", "delta": 3})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.db.users.find_one(self.child)["points"], 40)
        self.assertEqual(self.web.get(path, base_url=legacy.HOST).status_code, 200)
