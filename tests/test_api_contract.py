"""Contract gate. See docs/api/v1/README.md for the local verification command."""
import csv
import io
import json
import re
import unittest
from pathlib import Path

from flask import request, request_finished

import test_api_v1 as family
import test_multifamily as legacy
from scripts import mock_api_v1 as mock

try:
    from jsonschema import Draft202012Validator, FormatChecker
    from openapi_spec_validator import validate
except ImportError:
    validate = None

DOC = mock.SPEC
ROOT = Path(__file__).resolve().parents[1]
PUBLIC = "/api/public/v1/"
BASE = "/api/v1"


def resolve(item):
    if "$ref" in item:
        return DOC["components"][item["$ref"].split("/")[-2]][item["$ref"].split("/")[-1]]
    return item


def match(schema, instance):
    full = {"components": DOC["components"], **schema}
    Draft202012Validator(full, format_checker=FormatChecker()).validate(instance)


class ContractInventory(unittest.TestCase):
    def test_all_routes_and_error_dictionary(self):
        app = legacy.app_for_test()
        self.addCleanup(app.extensions["mongo_client"].close)
        actual = {(re.sub(r"<(\w+)>", r"{\1}", rule.rule), verb.lower(), rule.endpoint.split(".")[-1])
                  for rule in app.url_map.iter_rules() if rule.rule.startswith((BASE + "/", PUBLIC))
                  for verb in rule.methods - {"HEAD", "OPTIONS"}}
        documented = {(path, verb, op["operationId"])
                      for path, methods in DOC["paths"].items() for verb, op in methods.items()}
        self.assertEqual(actual, documented)
        self.assertEqual(len([r for r in actual if r[0].startswith(BASE+"/")]),42)
        self.assertEqual(len(actual),44)
        self.assertEqual(DOC["openapi"],"3.1.1")
        self.assertEqual(app.config["SESSION_COOKIE_NAME"], DOC["components"]["securitySchemes"]["sessionCookie"]["name"])
        reference = (ROOT/"docs/api/v1/errors.zh-CN.md").read_text(encoding="utf8")
        codes = {code for response in DOC["components"]["responses"].values()
                 for code in response["content"]["application/json"]["examples"]}
        for file in ("app/views/api_v1/__init__.py","app/views/api_v1/management.py","app/__init__.py"):
            handled = set(re.findall(r'problem\(\d+, "(\w+)"', (ROOT/file).read_text(encoding="utf8")))
            self.assertFalse(handled - codes)
        self.assertTrue(all(f"| {code} |" in reference for code in codes))

    def test_mock_requests_and_files(self):
        collection = (ROOT/"docs/api/v1/requests.http").read_text(encoding="utf8")
        cases = collection.split("### ")[1:]
        self.assertEqual(len(cases),45)
        for block in cases:
            head, _, payload = block.strip().partition("\n\n")
            verb, path = head.splitlines()[1].split(" ")
            code, mime, value, headers = mock.response(verb, path.replace("{{base}}",""), json.loads(payload or "{}"), {})
            self.assertIn(code, (200,201,204))
            if "/exports" in path:
                self.assertIn("attachment", headers["Content-Disposition"])
                self.assertEqual(mime,"text/csv" if "column" in path else "application/json")
        self.assertEqual(mock.response("GET",BASE+"/ledger",{},{"X-Mock-Example":"empty"})[2]["items"],[])
        self.assertEqual(mock.response("POST",BASE+"/session/login",{},{"X-Mock-Status":"401"})[2]["error"]["code"],
                         "sign_in_failed")
        self.assertEqual(mock.response("GET",BASE+"/session",{},{"X-Mock-Example":"unlocked"})[2]["member"]["role"],"kid")

    @unittest.skipUnless(validate, "Install requirements-contract.txt")
    def test_openapi_and_every_example(self):
        validate(DOC)
        for methods in DOC["paths"].values():
            for verb, op in methods.items():
                params = [resolve(p)["name"] for p in op["parameters"]]
                if verb != "get":
                    self.assertIn("X-CSRF-Token",params)
                    if not op["operationId"] in {"sign_in","lock","unlock","renew","sign_out"}:
                        self.assertIn("X-Questly-Scope",params)
                if "201" in op["responses"]:
                    self.assertIn("Idempotency-Key",params)
                for part in [op.get("requestBody",{}),*op["responses"].values()]:
                    for content in resolve(part).get("content",{}).values():
                        for example in content["examples"].values():
                            with self.subTest(endpoint=op["operationId"]):
                                match(content["schema"], example["value"])


@unittest.skipUnless(validate and legacy.URI, "Install requirements-contract.txt and use a disposable replica set")
class LiveContract(unittest.TestCase):
    setUp = family.FamilyApiAcceptance.setUp
    tearDown = legacy.MultiFamilyTests.tearDown
    call = family.FamilyApiAcceptance.call
    login = family.FamilyApiAcceptance.login

    def test_actual_responses_from_every_operation(self):
        successes, failures = set(), set()

        def inspect(sender, response):
            resp = response
            if not request.url_rule or not request.path.startswith((BASE + "/",PUBLIC)):
                return resp
            path = re.sub(r"<(\w+)>", r"{\1}",request.url_rule.rule)
            op = DOC["paths"][path][request.method.lower()]
            declared = resolve(op["responses"][str(resp.status_code)])
            if resp.status_code >= 400:
                failures.add(path)
                self.assertIn(resp.json["error"]["code"],declared["content"]["application/json"]["examples"])
            else:
                successes.add(path)
                if "requestBody" in op:
                    match(op["requestBody"]["content"]["application/json"]["schema"], request.json)
            self.assertTrue(resp.cache_control.no_store)
            if resp.status_code == 204:
                self.assertFalse(resp.data)
                return resp
            if path.endswith("/exports") and resp.status_code == 200:
                self.assertIn("attachment",resp.headers["Content-Disposition"])
            schema = declared["content"][resp.mimetype]["schema"]
            if resp.mimetype == "text/csv":
                csv_text = resp.get_data(as_text=True)
                match(schema,csv_text)
                self.assertEqual(next(csv.reader(io.StringIO(csv_text.lstrip("\ufeff")))),["编号","积分变动"])
            else:
                match(schema,resp.json)
            return resp

        request_finished.connect(inspect, self.app)
        self.addCleanup(request_finished.disconnect, inspect, self.app)
        family.FamilyApiAcceptance.test_every_endpoint_from_two_independent_devices(self)
        client = self.app.test_client()
        for path, methods in DOC["paths"].items():
            verb = next(iter(methods))
            url = re.sub(r"{\w+}", "000000000000000000000001", path)
            if url.startswith(PUBLIC):
                self.assertEqual(client.get(url,base_url=legacy.HOST).status_code,200)
                url += "?language=invalid"
            resp = client.open(url,method=verb.upper(),base_url=legacy.HOST)
            if path == BASE+"/session/bootstrap":
                self.assertEqual(resp.status_code, 200)
            else:
                self.assertIn(resp.status_code, (400,401,422),path)
        session = self.call(self.web,"/session").json
        self.call(self.web,"/parent/exports",session,{"format":"json"})
        self.call(self.web,"/dashboard?days=7")
        self.call(self.web,"/pet-events?limit=0",status=422)
        self.call(self.web,"/ledger?kid_id="+str(self.child)+"&limit=101",status=422)
        self.call(self.web,"/parent/exports",session,{"format":"csv","table":"unknown"},status=422)
        self.assertEqual(successes,set(DOC["paths"]))
        self.assertEqual(failures,set(DOC["paths"])-{BASE+"/session/bootstrap"})

    def test_changed_scope_and_cross_family_are_denied(self):
        parent = self.login(self.web)
        self.call(self.web, "/session/lock", parent, {}, status=204)
        self.call(self.web, "/dashboard",status=403)
        kid = self.call(self.web, "/session").json
        self.call(self.web, "/session/unlock", kid, {"member_id":str(self.child),"pin":"4321"})
        kid = self.call(self.web, "/session").json
        self.call(self.web, "/parent/pending",status=403)
        stale = dict(kid,scope=parent["scope"])
        res = self.call(self.web, "/parent/kids/"+str(self.child)+"/adjustments", stale, {"reason":"测试","delta":1},
                        key="scope-test-0000001", status=409)
        self.assertEqual(res.json["error"]["code"],"member_scope_changed")
        with self.app.app_context():
            other = self.root.accounts.insert_one({"username":"second"}).inserted_id
            fid = family.create_family(other,"第二个家庭","Asia/Shanghai","另一位家长","2468")
            db = family.family_db(fid)
            sibling = family.create_kid(db,"第二个孩子","🐶","#004cb0",pin="4321")
        self.call(self.web,"/dashboard?kid_id="+str(sibling),status=404)
        self.call(self.web,"/ledger?kid_id="+str(sibling),status=404)
        self.call(self.web,"/session/logout",kid,{},status=204)
        self.call(self.web,"/session",status=401)
