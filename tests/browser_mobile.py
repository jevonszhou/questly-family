"""Real HTTP origin, Chrome and service workers, with an isolated in-memory family."""
from pathlib import Path
import sys
from threading import Thread

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server, WSGIRequestHandler

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_review_feedback import ReviewTests


class QuietHandler(WSGIRequestHandler):
    def log_request(self, *args, **kwargs):
        pass


class Site:
    def __init__(self, case):
        self.case = case
        self.port = 0
        self.server = None
        self.writes = []

        @case.app.before_request
        def trace_actions():
            from flask import request
            if request.method == "POST":
                self.writes.append(request.path)

    def start(self):
        self.server = make_server("127.0.0.1", self.port, self.case.app, request_handler=QuietHandler)
        self.port = self.server.server_port
        self.origin = f"http://127.0.0.1:{self.port}"
        self.thread = Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.thread.join()
            self.server = None


def context_for(browser, **kwargs):
    context = browser.new_context(**kwargs)
    context.set_default_timeout(10000)
    context.route("https://fonts.**", lambda route: route.abort())
    return context


def check_worker(browser, site):
    print("Checking worker registration and public asset cache", flush=True)
    context = context_for(browser, viewport={"width": 390, "height": 844})
    page = context.new_page()
    page.goto(site.origin + "/parent/settings")
    expect(page.locator("[data-check-update]")).to_be_visible()
    page.wait_for_function("navigator.serviceWorker.controller !== null")
    page.goto(site.origin + "/parent/history")
    page.evaluate("fetch('/api/v1/ledger').then(r => r.json())")
    page.evaluate("fetch('/static/icons/icon.svg?private-test=yes')")
    assets = page.evaluate("""async () => {
      const names = await caches.keys();
      const bucket = await caches.open(names.find(n => n.startsWith('questly-static-')));
      return (await bucket.keys()).map(r => r.url);
    }""")
    assert site.origin + "/static/offline.html" in assets
    assert all(url.startswith(site.origin + "/static/") and "private-test" not in url for url in assets)
    assert not site.writes
    print("Checking offline cold start and reconnection", flush=True)
    site.stop()
    try:
        cold = context.new_page()
        result = cold.goto(site.origin + "/parent/history")
        assert result.status == 503 and result.from_service_worker
        expect(cold.locator("h1")).to_have_text("暂时无法连接家庭服务器")
        assert "小禾" not in cold.content()
        assert "积分变动" not in cold.content()
    finally:
        site.start()
    cold.locator("a").click()
    expect(cold.locator(".q-overview")).to_be_visible()
    assert not site.writes
    print("Checking retirement of the worker and versioned cache", flush=True)
    site.case.app.config["PWA_ENABLED"] = False
    cold.goto(site.origin + "/parent/settings")
    cold.wait_for_function("""async () => !(await navigator.serviceWorker.getRegistration('/'))
      && !(await caches.keys()).some(k => k.startsWith('questly-static-'))""")
    expect(cold.locator('link[rel="manifest"]')).to_have_count(0)
    context.close()
    site.case.app.config["PWA_ENABLED"] = True


def run():
    case = ReviewTests()
    site = None
    try:
        case.setUp()
        case.catalog_fixture()
        case.app.config.update(PWA_ENABLED=True, PARTIAL_FORMS=True, KID_PARTIAL_NAVIGATION="all")
        site = Site(case)
        site.start()
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome")
            check_worker(browser, site)
            browser.close()
    finally:
        if site:
            site.stop()
        case.doCleanups()


if __name__ == "__main__":
    run()
