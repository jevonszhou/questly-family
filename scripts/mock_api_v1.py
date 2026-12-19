"""Loopback-only, stateless examples. Never loads Flask, secrets or MongoDB."""
import argparse
import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

SPEC = json.loads((Path(__file__).resolve().parents[1] / "docs/api/v1/openapi.json").read_text(encoding="utf-8"))
ROUTES = [(re.compile(re.sub(r"\{\w+\}", "[^/]+", path)), verb.upper(), operation)
          for path, methods in SPEC["paths"].items() for verb, operation in methods.items()]


def response(method, url, body, headers):
    target = urlsplit(url)
    query = parse_qs(target.query)
    allowed = [verb for pattern, verb, _ in ROUTES if pattern.fullmatch(target.path)]
    if allowed and method not in allowed:
        return 405, "application/json", {"error": {"code": "method_not_allowed"}}, {"Allow": ", ".join(allowed)}
    for pattern, verb, operation in ROUTES:
        if not pattern.fullmatch(target.path) or verb != method:
            continue
        responses = operation["responses"]
        default = "201" if "201" in responses else next(iter(responses))
        status = headers.get("X-Mock-Status", default)
        if status not in responses:
            break
        data = responses[status]
        if "$ref" in data:
            data = SPEC["components"]["responses"][data["$ref"].split("/")[-1]]
        if status == "204":
            return 204, "", None, {}
        extra = {}
        mime = "application/json"
        variant = headers.get("X-Mock-Example")
        if status == "200" and operation["operationId"] == "exports":
            if body.get("format") == "csv":
                mime = "text/csv"
            extra["Content-Disposition"] = "attachment; filename=example." + mime.split("/")[1]
        if status == "200" and operation["operationId"] == "pending" and query.get("category") == ["redemptions"]:
            variant = variant or "redemptions"
        samples = data["content"][mime]["examples"]
        variant = variant or next(iter(samples))
        if variant not in samples:
            break
        return int(status), mime, samples[variant]["value"], extra
    else:
        return 404, "application/json", {"error": {"code": "not_found"}}, {}
    return 400, "application/json", {"error": {"code": "unknown_mock_example"}}, {}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def handle_request(self):
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 <= size <= 65536:
                raise ValueError
            payload = json.loads(self.rfile.read(size)) if size else {}
            if not isinstance(payload, dict):
                raise ValueError
            code, mime, data, headers = response(self.command, self.path, payload, self.headers)
        except (ValueError, RecursionError):
            code, mime, data, headers = 422, "application/json", {"error": {"code": "invalid_input"}}, {}
        self.send_response(code)
        self.send_header("Cache-Control", "no-store")
        for key, value in headers.items():
            self.send_header(key, value)
        raw = b""
        if mime:
            raw = (json.dumps(data, ensure_ascii=False) if mime == "application/json" else data).encode()
            self.send_header("Content-Type", mime + "; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    do_GET = do_POST = do_PUT = handle_request


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=48601)
    args = parser.parse_args()
    with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
        print(f"Questly mock · http://127.0.0.1:{server.server_port}", flush=True)
        server.serve_forever()
