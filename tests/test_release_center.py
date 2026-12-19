"""Independent rollout, eligibility, signed previews and two-site consistency."""
import html
import io
import re
import unittest
from copy import deepcopy

import test_api_v1 as family
import test_multifamily as legacy
from app.services import releases as rel
from app.version import VERSION_LABEL

HUB = "/ops?section=releases"
APPLY = "/ops/releases"
PUBLIC = "/api/public/v1/"
MARKER = "QuestlyHarmony/1.0.28 QuestlyBuild/1000028"
STORE = "https://appgallery.huawei.com/app/C100000000"


def field(text, name):
    return html.unescape(re.search('name="' + name + '" value="([^"]*)"', text)[1])


def change(channel="invite", **kwargs):
    form = dict(app_id=rel.BUNDLE, version="1.0.30", build="1000030", platform="harmony", channel=channel,
                starts="2025-12-20T15:00", ends="", date="2025-12-20", url=STORE, kind="new", scope="all",
                requires="", zh_CN="样例功能", en="Example feature")
    return {**form, **kwargs}


class ManifestRules(unittest.TestCase):
    def test_strict_envelope(self):
        records = rel.repository()
        self.assertEqual(len(records), 9)
        self.assertEqual(records, rel.unpack(rel.canonical(rel.envelope(records)).encode()))
        for bad in (b"null", b'{"revision":1,"revision":1}', b"{}", b"\xff", b"false", b'{"records":[{}]}'):
            self.assertRaises(ValueError, rel.unpack, bad)
        for edits in ({"accounts":[]}, {"stage":"published"}, {"build": False}, {"notes":[]},
                      {"url":"http://example.org/"}, {"ancestors":["not a hash"]}):
            row = dict(list(records.values())[-1], **edits)
            self.assertRaises(ValueError, rel.validate, row)

    def test_lineage_and_dates(self):
        rows = rel.repository()
        name = next(k for k in rows if k.startswith("harmony"))
        first = rows[name]
        r2 = rel.revise(first, dict(first, date="2026-12-20"))
        r3 = rel.revise(r2, dict(r2, stage="withdrawn"))
        updated, changed = rel.merge(rows, {name:r3})
        self.assertEqual(changed, [name])
        self.assertFalse(rel.merge(updated, {name:r3})[1])
        self.assertRaises(rel.Conflict, rel.merge, updated, {name:r2})
        self.assertRaises(rel.Conflict, rel.merge, updated, {name:rel.revise(r3, dict(r3,date="2026-12-21"))})
        other = rel.revise(first, dict(first, stage="withdrawn"))
        self.assertRaises(rel.Conflict, rel.merge, {name:r2}, {name:other})
        fake = dict(rows["web:"+VERSION_LABEL], version="9.9.9 Beta")
        self.assertRaises(ValueError, rel.merge, rows, {rel.key(fake):fake})


@unittest.skipUnless(legacy.URI, "Disposable replica set required")
class ReleaseTests(unittest.TestCase):
    setUp = family.FamilyApiAcceptance.setUp
    tearDown = legacy.MultiFamilyTests.tearDown
    operator = family.FamilyApiAcceptance.operator
    get = legacy.MultiFamilyTests.get
    post = legacy.MultiFamilyTests.post
    call = family.FamilyApiAcceptance.call
    login = family.FamilyApiAcceptance.login

    def send(self, admin, action, **form):
        base = rel.envelope(rel.catalog(self.root))["digest"]
        return self.post(admin, HUB, HUB, action=action, base=base, **form).get_data(as_text=True)

    def confirm(self, admin, preview, action):
        return self.post(admin, APPLY, HUB, action=action, reason="测试", ticket=field(preview, "ticket"),
                         manifest=field(preview, "manifest"))

    def test_invitation_never_public_or_portable(self):
        self.login(self.web)
        admin = self.operator()
        self.assertIn('name="app_id" required value="com.questly.family"', self.get(admin,HUB+"&edit=new").text)
        edit = self.get(admin,HUB+"&edit=harmony:com.questly.family:1000028:public").text
        self.assertIn('name="version" value="1.0.28"',edit)
        self.assertIn('仅保留历史说明', edit)
        self.confirm(admin, self.send(admin, "save", **change()), "save")
        identity = "harmony:com.questly.family:1000030:invite"
        def query():
            return self.web.get("/parent/releases/check", base_url=legacy.HOST, headers={"User-Agent": MARKER}).json
        self.assertEqual(query()["status"], "unknown")
        rel_data = self.get(admin, APPLY+"/manifest").get_data()
        grant = dict(ident=identity, account=str(self.account), base=rel.envelope(rel.catalog(self.root))["digest"],
                     reason="已验证", verified="yes")
        self.post(admin, APPLY, HUB, action="grant", **grant)
        self.assertEqual(query()["url"], STORE)
        self.assertEqual(self.get(admin, APPLY+"/manifest").get_data(), rel_data)
        self.assertNotIn(str(self.account).encode(), rel_data)
        self.assertEqual(self.get(self.web, PUBLIC+"client/config?platform=harmony&app_id="+rel.BUNDLE+
                                  "&build=1000028").json["update"]["status"], "unknown")
        self.assertEqual(self.get(self.web, PUBLIC+"releases?channel=invite").status_code,422)
        self.assertNotIn("1.0.30", self.get(self.web, PUBLIC+"releases").text)
        self.assertIn("邀请测试", self.get(self.web, "/parent/settings").text)
        other = self.app.test_client()
        self.login(other, kid=True)
        self.assertNotEqual(self.get(other, "/parent/releases/check").status_code, 200)
        self.post(admin, APPLY, HUB, action="revoke", **grant)
        self.assertEqual(query()["status"], "unknown")
        self.assertTrue(self.root.ops_audit_logs.find_one({"action":"release:grant"}))

    def test_admin_preview_draft_and_conflicts(self):
        for role in ("support", "billing"):
            visitor = self.operator(role)
            self.assertEqual(self.get(visitor, HUB).status_code, 403)
            self.assertEqual(self.get(visitor, APPLY+"/manifest").status_code, 403)
            self.assertEqual(self.post(visitor, APPLY, "/ops", action="draft", reason="x").status_code,403)
        admin = self.operator()
        base = rel.envelope(rel.catalog(self.root))["digest"]
        self.post(admin, APPLY, HUB, action="draft", reason="待翻译", base=base, **change(en=""))
        self.assertEqual(self.root.release_drafts.count_documents({}), 1)
        token = rel.digest(self.root.release_drafts.find_one()["data"])
        self.assertIn("草稿已更改", self.send(admin, "save", **change()))
        self.assertIn("缺少中英文说明", self.send(admin, "save", draft_base=token, **change(en="")))
        self.assertIn("只允许官方商店", self.send(admin, "save", **change(url="https://appgallery.huawei.com@unsafe.test/app")))
        self.assertNotIn("1.0.30", self.get(admin, APPLY+"/manifest").text)
        p = self.send(admin, "save", draft_base=token, **change())
        self.assertEqual(self.root.release_catalog.count_documents({}),0)
        q = self.send(admin, "save", **change("public",build="1000031"))
        self.confirm(admin, p, "save")
        self.confirm(admin, q, "save")
        self.assertNotIn("1000031", self.get(admin,APPLY+"/manifest").text)
        self.assertEqual(self.root.release_drafts.count_documents({}),0)
        self.assertEqual(self.root.release_backups.count_documents({}),1)
        self.assertEqual(self.root.ops_audit_logs.count_documents({"action":"release:save"}),1)

    def test_web_and_app_release_channels(self):
        for lang in ("zh_CN", "en"):
            params = "?platform=harmony&app_id=" + rel.BUNDLE + "&build=1000029&language=" + lang
            listing = self.get(self.web, PUBLIC + "releases" + params).json
            self.assertEqual(listing["web_version"], "1.0.6 Beta")
            app = [row for row in listing["releases"] if row["platform"] == "harmony"]
            self.assertEqual([(r["version"], r["build"], r["channel"], r["date"], r["status"]) for r in app],
                             [("1.0.29", 1000029, "history", "", "installed"),
                              ("1.0.28", 1000028, "history", "", "history")])
            for record in listing["releases"]:
                self.assertTrue(all(n["text"] for n in record["notes"]))
            self.assertEqual(self.get(self.web, PUBLIC + "client/config" + params).json["update"], {"status": "unknown"})

    def test_public_eligibility_and_fallback(self):
        self.login(self.web)
        admin = self.operator()
        self.app.config["FAMILY_API_V1"] = False
        self.assertEqual(self.get(self.web, "/api/v1/session").status_code,404)
        self.assertEqual(len(self.get(self.web, PUBLIC+"releases").json["releases"]),9)
        self.assertEqual(self.get(self.web, PUBLIC+"releases?language=xx").status_code,422)
        self.assertEqual(self.get(self.web, PUBLIC+"client/config?build=0").status_code,422)
        with self.get(self.web,"/parent/releases/archive") as archive:
            self.assertEqual(archive.status_code,200)
            self.assertIn("Pre-beta", archive.text)
        url = PUBLIC+"client/config?platform=harmony&app_id="+rel.BUNDLE
        def status(suffix):
            resp = self.get(self.web, url+suffix)
            self.assertTrue(resp.cache_control.no_store)
            return resp.json["update"]["status"]
        self.assertEqual(status("&build=1"), "unknown")
        for build, stamps in (("1000031", {"starts":"2099-12-20T15:00"}),("1000032", {"ends":"2025-12-21T10:00"})):
            self.confirm(admin, self.send(admin,"save",**change("public",build=build, **stamps)), "save")
        self.assertEqual(status("&build=1"),"unknown")
        self.confirm(admin,self.send(admin,"save",**change("public")),"save")
        self.assertEqual(status(""),"unknown")
        self.assertEqual(status("&build=1000028"),"update")
        self.assertEqual(status("&build=1000030"),"current")
        self.assertEqual(status("&build=1000031"),"unknown")
        self.assertEqual(self.get(self.web, PUBLIC+"client/config?platform=unknown&build=1").json["update"]["status"],"unknown")
        self.confirm(admin,self.send(admin,"withdraw",ident="harmony:com.questly.family:1000030:public"),"withdraw")
        self.assertEqual(status("&build=1000028"),"unknown")
        self.app.config["RELEASE_CENTER"]=False
        self.assertEqual(self.get(self.web, PUBLIC+"releases").status_code,404)
        self.assertIn("release-timeline",self.get(self.web, "/parent/settings").text)

    def test_two_independent_sites(self):
        admin = self.operator()
        self.confirm(admin, self.send(admin,"migrate"),"migrate")
        self.confirm(admin, self.send(admin,"save", **change("public")),"save")
        raw = self.get(admin,APPLY+"/manifest").get_data()
        second = ReleaseTests(self._testMethodName)
        second.setUp()
        self.addCleanup(second.tearDown)
        target = second.operator()
        for _ in range(2):
            preview = second.send(target,"import", manifest=(io.BytesIO(raw),"manifest.json"))
            second.confirm(target,preview,"import")
            self.assertEqual(second.get(target,APPLY+"/manifest").get_data(),raw)
        self.assertEqual(second.root.ops_audit_logs.count_documents({"action":"release:import"}),1)
        self.assertEqual(second.root.release_access.count_documents({}),0)
        bad = raw.replace(b"1000030",b"1000999")
        self.assertNotIn('name="ticket"', second.send(target,"import",manifest=(io.BytesIO(bad),"x.json")))
        self.assertEqual(second.get(target,APPLY+"/manifest").get_data(),raw)
