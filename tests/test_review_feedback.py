import re
import unittest
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

from bson import ObjectId
from flask import g

from app import create_app
from app.models import toggle_subtask
from app.services.quests import decide_quest_claim


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.db = MagicMock()
        self.kid = {"_id": ObjectId(), "role": "kid", "name": "小禾", "points": 80}
        self.parent = {"_id": ObjectId(), "role": "parent", "name": "大禾"}
        self.family = ObjectId()
        self.user = self.parent
        self.member_role = "owner"

        def identity():
            g.user = self.user
            g.family_id = self.family
            g.membership = {"role": self.member_role, "user_id": self.parent["_id"]}
            g.account_session = {"_id": "test-session"}
            g.is_family_parent = self.user == self.parent

        for target in ("app.get_db", "app.views.parent.get_db", "app.views.kid.get_db",
                       "app.views.reports.get_db", "app.views.billing.get_db", "app.views.public.get_db"):
            self.enterContext(patch(target, return_value=self.db))
        self.db.family_settings.find_one.return_value = {"family_name": "小禾之家"}
        self.db.notifications.count_documents.return_value = 0
        self.db.redemptions.count_documents.return_value = 0
        self.db.quest_claims.count_documents.return_value = 0
        with patch("app.load_access", identity):
            self.app = create_app({"TESTING": True, "SECRET_KEY": "test"})
        self.addCleanup(self.app.extensions["mongo_client"].close)
        self.client = self.app.test_client()
        self.claim = {"_id": ObjectId(), "kid_id": self.kid["_id"], "kid_name": "小禾",
                      "quest_title": "阅读", "points": 10, "status": "pending",
                      "created_at": datetime.now(timezone.utc), "submit_note": "<b>读完了</b>"}

    def form_tokens(self, page):
        return {key: re.search(f'name="{key}" value="([^"]+)"', page).group(1)
                for key in ("_csrf", "_member_scope")}

    def test_stale_member_cannot_adjust_and_deleted_task_keeps_claims(self):
        with patch("app.views.parent.pending_claims", return_value=[self.claim]):
            page = self.client.get("/parent/approvals").get_data(as_text=True)
        fields = self.form_tokens(page)
        self.user = dict(self.parent, _id=ObjectId())
        self.assertEqual(self.client.post("/parent/award", data=fields).status_code, 409)
        self.db.transactions.insert_one.assert_not_called()
        self.user = self.parent
        task_id = ObjectId()
        self.db.quests.find_one.return_value = {"_id": task_id, "title": "阅读"}
        result = self.client.post("/parent/quests/" + str(task_id), data=dict(fields, action="delete"))
        self.assertEqual(result.status_code, 302)
        self.db.quests.delete_one.assert_called_once_with({"_id": task_id})
        self.db.quest_claims.delete_many.assert_not_called()

    def test_approval_note_is_escaped_and_route_rejects_missing_decision(self):
        with patch("app.views.parent.pending_claims", return_value=[self.claim]):
            page = self.client.get("/parent/approvals").get_data(as_text=True)
        self.assertIn("&lt;b&gt;读完了&lt;/b&gt;", page)
        self.assertIn('name="review_note"', page)
        data = dict(self.form_tokens(page), review_note="再读一次")
        url = "/parent/approvals/quest/" + str(self.claim["_id"])
        with patch("app.views.parent.decide_quest_claim", return_value=None) as decide:
            self.assertEqual(self.client.post(url, data=data).status_code, 400)
            decide.assert_not_called()
            response = self.client.post(url, data=dict(data, decision="reject"))
            self.assertEqual(response.status_code, 302)
            self.assertEqual(decide.call_args.kwargs["review_note"], "再读一次")


    def sample_history(self):
        self.db.users.find.return_value.sort.return_value = [self.kid]
        entry = dict(self.claim, reason=" =1+1", delta=-10, kind="parent_deduct",
                     idempotency_key="hidden-field")
        self.db["transactions"].find.return_value.sort.return_value.limit.return_value = [entry]
        return entry

    @patch("app.views.reports.billing.entitlement_end", return_value=None)
    @patch("app.views.reports.billing.analysis_allowed", return_value=True)
    def test_history_export_scopes_dates_and_escapes_cells(self, allowed, _end):
        self.sample_history()
        fields = {"kid_id": str(self.kid["_id"]), "start": "2026-12-12",
                  "end": "2026-12-12", "filter": "parent_deduct"}
        page = self.client.get("/parent/history", query_string=fields)
        self.assertIn("导出表格", page.get_data(as_text=True))
        query = self.db["transactions"].find.call_args.args[0]
        self.assertEqual(query["kid_id"], self.kid["_id"])
        self.assertEqual(query["kind"], "parent_deduct")
        dates = query["created_at"]
        self.assertEqual((dates["$lt"] - dates["$gte"]).days, 1)
        fields.update(self.form_tokens(page.get_data(as_text=True)))
        url = "/parent/history/export"
        csv = self.client.post(url, data=dict(fields, format="csv", privacy="full")).get_data(as_text=True)
        self.assertIn("' =1+1", csv)
        self.assertIn(",-10,", csv)
        result = self.client.post(url, data=dict(fields, format="json"))
        self.assertEqual(result.json[0]["积分变动"], -10)
        self.assertEqual(result.json[0]["原因"], "已隐藏")
        self.assertEqual(result.json[0]["孩子"], "已隐藏")
        self.assertNotEqual(result.json[0]["孩子编号"], fields["kid_id"])
        self.assertEqual(self.db.audit_logs.insert_one.call_args.args[0]["privacy"], "脱敏")
        self.assertNotIn("hidden-field", result.get_data(as_text=True))
        self.assertEqual(self.db.audit_logs.insert_one.call_count, 2)
        allowed.return_value = False
        self.assertEqual(self.client.post(url, data=dict(fields, format="json")).status_code, 403)
        self.assertEqual(self.db.audit_logs.insert_one.call_count, 2)

    def test_data_fields_ownership_and_export_limit(self):
        self.catalog_fixture()
        page = self.client.get("/parent/data?cols=delta&cols=balance_after")
        html = page.get_data(as_text=True)
        self.assertIn("选择显示和导出的字段（已选 2 列）", html)
        self.assertIn("操作审计", html)
        self.assertNotIn(" =1+1", html)
        fields = self.form_tokens(html)
        url = "/parent/history/export"
        fields.update(format="json", cols=["delta", "balance_after"])
        result = self.client.post(url, data=fields)
        self.assertEqual(result.json, [{"积分变动": -10, "变动后余额": ""}])
        self.assertEqual(self.db.audit_logs.insert_one.call_args.args[0]["fields"], "积分变动、变动后余额")
        for bad in ({"cols": "pin_hash"}, {"choose": "1", "cols": []},
                    {"privacy": "invalid"}, {"transaction": str(ObjectId())}):
            self.assertEqual(self.client.post(url, data=dict(fields, **bad)).status_code, 400)
        self.db["transactions"].find.return_value.sort.return_value.limit.return_value = [self.claim] * 5001
        self.assertEqual(self.client.post(url, data=fields).status_code, 413)
        self.member_role = "parent"
        self.assertEqual(self.client.get("/parent/data?tab=audit").status_code, 403)
        self.assertEqual(self.client.post(url, data=fields).status_code, 409)
        fields.update(self.form_tokens(self.client.get("/parent/history").get_data(as_text=True)))
        self.assertEqual(self.client.post(url, data=fields).status_code, 403)
        self.assertEqual(self.db.audit_logs.insert_one.call_count, 1)
        with patch("app.views.reports.billing.analysis_allowed", return_value=False):
            self.assertEqual(self.client.get("/parent/data").status_code, 403)

    def test_my_history_always_scopes_related_records_to_child(self):
        self.catalog_fixture()
        self.user = self.kid
        txn = ObjectId()
        response = self.client.get("/me/history?tab=pets&transaction=" + str(txn))
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("导出表格", response.get_data(as_text=True))
        self.assertEqual(self.db["pet_events"].find.call_args.args[0],
                         {"transaction_id": txn, "kid_id": self.kid["_id"]})
        self.assertEqual(self.client.get("/me/history?tab=audit").status_code, 404)
        self.assertEqual(self.client.get("/me/history?kid_id=" + str(ObjectId())).status_code, 403)

    def test_ledger_pagination_is_child_scoped(self):
        entry = self.sample_history()
        self.user = self.kid
        self.db["transactions"].find.return_value.sort.return_value.limit.return_value = [entry] * 31
        url = "/api/v1/ledger"
        self.assertEqual(self.client.get(url + "?kid_id=" + str(ObjectId())).status_code, 403)
        result = self.client.get(url).json
        self.assertEqual(len(result["items"]), 30)
        self.assertNotIn("idempotency_key", result["items"][0])
        self.client.get(url, query_string={"cursor": result["next_cursor"]})
        query = self.db["transactions"].find.call_args.args[0]
        self.assertEqual(query["kid_id"], self.kid["_id"])
        self.assertEqual(query["$or"][1]["_id"]["$lt"], entry["_id"])
        for invalid in ("?cursor=bad", "?start=oops", "?start=2026-11-22&end=2026-11-21"):
            self.assertEqual(self.client.get(url + invalid).status_code, 400)

    def test_rejection_records_feedback_and_creates_no_credit(self):
        session = self.db.client.start_session.return_value.__enter__.return_value
        session.with_transaction.side_effect = lambda callback: callback(session)
        claims = self.db.quest_claims
        claims.find_one_and_update.return_value = dict(self.claim, review_note="再读一次")
        decide_quest_claim(self.db, self.claim["_id"], False, self.parent, " 再读一次 ")
        self.assertEqual(claims.find_one_and_update.call_args.args[1]["$set"]["review_note"],
                         "再读一次")
        self.assertEqual(self.db.notifications.insert_one.call_args.args[0]["body"], "再读一次")
        self.db.transactions.insert_one.assert_not_called()

    def test_repeated_step_request_sets_same_target(self):
        quest = {"_id": ObjectId(), "subtasks": [{"id": "a"}]}
        self.db.quest_progress.find_one.return_value = {"done": ["a"]}
        toggle_subtask(self.db, quest, self.kid, "once", "a", completed=True)
        self.assertIn("$addToSet", self.db.quest_progress.update_one.call_args.args[1])

    def test_kid_history_only_loads_own_claims(self):
        self.user = self.kid
        self.db.quest_claims.find.return_value.sort.return_value.limit.return_value = [
            dict(self.claim, status="rejected", review_note="再读一次")]
        page = self.client.get("/me/stuff").get_data(as_text=True)
        self.db.quest_claims.find.assert_called_once_with({"kid_id": self.kid["_id"]})
        self.assertIn("再读一次", page)
        self.assertIn("已退回", page)

    def dashboard_fixture(self, allowed=False):
        self.app.config.update(QUESTLY_UI="modern", PARTIAL_NAVIGATION="all")
        self.enterContext(patch("app.views.parent.list_kids", return_value=[self.kid]))
        self.enterContext(patch("app.views.parent.billing.analysis_allowed", return_value=allowed))
        self.enterContext(patch("app.views.parent.billing.entitlement_end", return_value=None))
        self.db.pets.find_one.return_value = {"name": "奶糖", "species": "dog", "hp": 85, "max_hp": 100}
        self.db.quest_claims.find.return_value.sort.return_value.limit.return_value = [self.claim]
        self.db.quest_claims.count_documents.return_value = 1

    def catalog_fixture(self):
        self.dashboard_fixture(allowed=True)
        self.sample_history()
        self.kid.update(avatar="🐯", color="#127653", pin_hash="set", lifetime_points=120)
        self.db.users.find_one.return_value = self.kid
        self.db.users.find.return_value.sort.return_value = [self.kid]
        self.enterContext(patch("app.views.parent.list_parents", return_value=[self.parent]))
        task = dict(_id=ObjectId(), title="阅读故事书", emoji="📖", repeat="once", active=True,
                    points=10, times_per_period=3, assigned_to=[self.kid["_id"]], subtasks=[])
        self.claim.update(quest_id=task["_id"], period="once", seq=0)
        self.db.quests.find.return_value.sort.return_value = [task]
        claims = self.db.quest_claims.find.return_value
        claims.__iter__.return_value = [self.claim]
        claims.sort.return_value.__iter__.return_value = [self.claim]
        reward = dict(_id=ObjectId(), title="公园野餐", emoji="🧺", cost=30, active=True,
                      stock_mode="periodic", stock_limit=3, stock_scope="family", stock_period="weekly")
        self.db.rewards.find.return_value.sort.return_value.__iter__.return_value = [reward]
        self.db.stock_usage.find_one.return_value = {"used": 2}
        self.db.pets.find_one.return_value.update(_id=ObjectId(), kid_id=self.kid["_id"])

    def test_stale_settings_and_language_changes(self):
        self.catalog_fixture()
        page = self.client.get("/parent/settings").get_data(as_text=True)
        fields = self.form_tokens(page)
        self.client.set_cookie("questly_locale", "en")
        self.assertEqual(self.client.get("/session/status", headers={
            "X-Questly-Scope": fields["_member_scope"]}).status_code, 409)
        self.client.delete_cookie("questly_locale")
        self.family = ObjectId()
        self.assertEqual(self.client.post("/parent/settings", data=dict(fields, family_name="旧家庭")).status_code, 409)
        self.assertEqual(self.client.post("/parent/layout", data=dict(fields, layout="modern")).status_code, 409)
        self.db.family_settings.update_one.assert_not_called()
        self.user = self.kid
        kid_fields = self.form_tokens(self.client.get("/me/theme").get_data(as_text=True))
        self.user = dict(self.kid, _id=ObjectId())
        self.assertEqual(self.client.post("/me/theme", data=kid_fields).status_code, 409)

    def test_scope_poll_and_pilot_rollback(self):
        self.catalog_fixture()
        def dashboard():
            return self.client.get("/parent/").get_data(as_text=True)

        def status(html):
            token = self.form_tokens(html)["_member_scope"]
            return self.client.get("/session/status", headers={"X-Questly-Scope": token})

        page = dashboard()
        self.assertIn("data-partial-scope", page)
        result = status(page)
        self.assertEqual(result.status_code, 200)
        self.assertIn("no-store", result.headers["Cache-Control"])
        self.assertEqual(result.json["approvals"], 1)
        self.assertIsNone(result.json["points"])
        self.assertEqual(set(result.json), {"unread", "approvals", "points", "revision"})
        self.assertEqual(self.client.get("/session/status").status_code, 409)
        self.user = self.kid
        self.assertEqual(status(page).status_code, 409)
        self.assertEqual(status(page).json, {"locked": True})
        kid_page = self.client.get("/me/").get_data(as_text=True)
        self.assertEqual(status(kid_page).json["points"], 80)
        self.assertEqual(status(kid_page).json["approvals"], 0)

        self.user = self.parent
        self.app.config["QUESTLY_PILOT_FAMILIES"] = str(ObjectId())
        self.assertNotIn("data-partial-scope", dashboard())
        self.assertNotIn("data-family-layout", dashboard())
        self.assertEqual(status(page).status_code, 409)
        self.app.config["QUESTLY_PILOT_FAMILIES"] += ", " + str(self.family)
        self.assertIn("data-family-layout", dashboard())
        self.app.config["QUESTLY_UI"] = "classic_only"
        self.assertNotIn("data-family-layout", dashboard())
        self.assertIn("data-partial-scope", dashboard())

    def test_catalog_and_child_progress_across_layouts(self):
        self.catalog_fixture()
        parent_pet = "/parent/kid/" + str(self.kid["_id"]) + "/pet"
        for layout in ("classic", "modern"):
            self.app.config["QUESTLY_UI"] = layout
            self.user = self.parent
            for path in ("/parent/family", "/parent/pet-rules", parent_pet,
                         "/parent/quests", "/parent/rewards"):
                self.assertEqual(self.client.get(path).status_code, 200, path)
            if layout == "modern":
                for path, phrase in (("/parent/quests", "还可提交 2 次"), ("/parent/rewards", "全家 · 本周期还可兑换 1 次")):
                    fragment = self.client.get(path, headers={"X-Questly-Partial": "main-v1"})
                    self.assertIn(phrase, fragment.json["mainHtml"])
            self.user = self.kid
            self.assertIn("还可提交 2 次", self.client.get("/me/").get_data(as_text=True))
            shop = self.client.get("/me/shop").get_data(as_text=True)
            self.assertIn("预计剩余 50 积分", shop)
            self.assertIsNone(self.db.stock_usage.find_one.call_args.args[0]["kid_id"])
            self.assertEqual(self.client.get("/me/pet").status_code, 200)
            self.assertEqual(self.client.get("/me/stuff").status_code, 200)
        self.claim.update(status="rejected", review_note="记得读完最后一页")
        page = self.client.get("/me/").get_data(as_text=True)
        self.assertIn("记得读完最后一页", page)
        self.assertIn("还可提交 3 次", page)

    def test_invalid_assignments_never_turn_into_all_children(self):
        self.catalog_fixture()
        page = self.client.get("/parent/quests").get_data(as_text=True)
        fields = self.form_tokens(page)
        self.db.users.count_documents.return_value = 0
        self.db.quests.find_one.return_value = {"_id": ObjectId(), "title": "阅读", "points": 5}
        for target in ("bad-id", str(ObjectId())):
            for url in ("/parent/quests", "/parent/quests/" + str(ObjectId())):
                result = self.client.post(url, data=dict(fields, title="测试任务", assigned_to=target))
                self.assertEqual(result.status_code, 302)
        self.db.quests.insert_one.assert_not_called()
        self.db.quests.update_one.assert_not_called()
        self.client.post("/parent/quests", data=dict(fields, title="所有孩子"))
        self.assertEqual(self.db.quests.insert_one.call_args.args[0]["assigned_to"], [])

    def test_restore_requires_bound_parent_and_revokes_old_unlock(self):
        self.catalog_fixture()
        self.kid["status"] = "inactive"
        fields = self.form_tokens(self.client.get("/parent/family").get_data(as_text=True))
        tx = self.db.client.start_session.return_value.__enter__.return_value
        tx.with_transaction.side_effect = lambda fn: fn(tx)
        url = "/parent/family/kids/" + str(self.kid["_id"])
        self.client.post(url, data=dict(fields, action="restore"))
        query, change = self.db.users.update_one.call_args.args
        self.assertEqual(query["status"], "inactive")
        self.assertEqual(change, {"$set": {"status": "active"}, "$inc": {"auth_version": 1}})
        self.assertEqual(self.db.audit_logs.insert_one.call_args.args[0]["action"], "kid.restored")
        self.user = dict(self.parent, _id=ObjectId())
        html = self.client.get("/parent/family").get_data(as_text=True)
        self.assertNotIn('value="restore"', html)
        self.assertEqual(self.client.post(url, data=dict(self.form_tokens(html), action="restore")).status_code, 403)

    def test_analysis_boundaries_and_unbalanced_accounts(self):
        from app.queries.statements import reconcile
        data = reconcile([dict(_id=1, name="甲", points=5), dict(_id=2, name="乙", points=5)],
                         [{"_id": {"kid": 1, "bucket": "net"}, "amount": 10}])
        self.assertEqual(data["discrepancies"], 2)
        self.catalog_fixture()
        url = "/membership/analysis"
        self.assertIn("暂无已审申请", self.client.get(url).get_data(as_text=True))
        self.assertEqual(self.client.get(url + "?kid_id=" + str(ObjectId())).status_code, 404)
        self.assertEqual(self.client.get(url + "?start=2020-01-01&end=2021-12-31").status_code, 400)
        self.user = self.kid
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_dashboard_has_full_and_partial_fallback_and_checks_membership(self):
        self.dashboard_fixture()
        html = self.client.get("/parent/").get_data(as_text=True)
        self.assertIn("家庭总览", html)
        self.assertIn("生命值 85 / 100", html)
        self.assertIn("本期任务进度", html)
        self.assertNotIn("积分趋势", html)
        self.db.transactions.aggregate.assert_not_called()
        partial = self.client.get("/parent/", headers={"X-Questly-Partial": "main-v1"})
        self.assertEqual(partial.json["schema"], "main-v1")
        self.assertIn("小禾", partial.json["mainHtml"])
        self.assertEqual(partial.headers["Cache-Control"], "no-store")
        self.assertEqual(self.client.get("/parent/?kid_id=" + str(ObjectId())).status_code, 404)

    def test_return_to_classic_layout(self):
        self.dashboard_fixture()
        fields = self.form_tokens(self.client.get("/parent/").get_data(as_text=True))
        response = self.client.post("/parent/layout", data=dict(fields, layout="classic"),
                                    follow_redirects=True)
        self.assertIn("体验新版", response.get_data(as_text=True))
        self.assertNotIn("q-overview", response.get_data(as_text=True))

    def test_entitled_trend_scoped_to_selected_child(self):
        self.dashboard_fixture(True)
        page = self.client.get("/parent/?days=30").get_data(as_text=True)
        self.assertIn("积分趋势", page)
        pipeline = self.db.transactions.aggregate.call_args.args[0]
        self.assertEqual(pipeline[0]["$match"]["kid_id"], self.kid["_id"])
        self.assertEqual(page.count('tabindex="0" aria-label='), 30)

    def test_refunds_are_separate_from_earnings(self):
        from zoneinfo import ZoneInfo
        from app.queries.dashboard import trend
        today = datetime(2026, 12, 12, 0, 10, tzinfo=ZoneInfo("Asia/Shanghai"))
        self.db.transactions.aggregate.return_value = [
            {"_id": {"date": "2026-12-12", "kind": kind}, "amount": amount}
            for kind, amount in (("quest", 10), ("refund", 30), ("redeem", -30))]
        totals = trend(self.db, self.kid["_id"], today, 7)
        self.assertEqual((totals["earned"], totals["spent"], totals["refund"]), (10, 30, 30))
        self.assertEqual(totals["days"][0]["date"], "2026-12-06")
        self.assertEqual(totals["days"][-1]["height"], 100)

    def test_child_banner_honors_pet_species_and_member_scope(self):
        self.dashboard_fixture()
        self.user = self.kid
        self.db.pets.find_one.return_value = {"name": "花花", "species": "cat", "hp": 50, "max_hp": 80}
        html = self.client.get("/me/").get_data(as_text=True)
        self.assertIn("花花", html)
        self.assertIn("🐱", html)
        self.assertNotIn("q-dog", html)
        self.assertNotIn("确认记账", html)
        self.assertEqual(self.client.get("/parent/", headers={"X-Questly-Partial": "main-v1"}).status_code, 403)
