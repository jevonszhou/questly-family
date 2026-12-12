"""Real HTTP origin, Chrome and service workers, with an isolated in-memory family."""
import os
from pathlib import Path
import sys
from threading import Event, Thread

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
        self.update = False
        self.install_probe = False
        self.standalone = Event()

        @case.app.after_request
        def inspect_window(response):
            from flask import request
            if self.install_probe and request.path == "/parent/" and response.mimetype == "text/html":
                # Only the synthetic test page reports its actual display mode.
                response.set_data(response.get_data() + b"""<script>
                  addEventListener("load", () => {
                    if (matchMedia("(display-mode: standalone)").matches &&
                        document.querySelector(".q-overview") && document.querySelector(".parent-dock")) {
                      fetch("/test-standalone");
                    } else {
                      fetch("/test-display-mode?browser=" + matchMedia("(display-mode: browser)").matches);
                    }
                  });
                </script>""")
            return response

        @case.app.before_request
        def trace_actions():
            from flask import request
            if self.install_probe and request.path == "/test-display-mode":
                print("Unexpected app display mode", request.args.get("browser"), flush=True)
                return "", 204
            if self.install_probe and request.path == "/test-standalone":
                self.standalone.set()
                return "", 204
            if self.update and request.path == "/service-worker.js" and case.app.config["PWA_ENABLED"]:
                worker = Path(case.app.static_folder, "service-worker.js").read_text(encoding="utf8")
                return case.app.response_class(worker.replace("questly-static-v", "questly-static-test-v"),
                                               mimetype="text/javascript")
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
    print("Checking update deferral and activation", flush=True)
    site.update = True
    page.locator("[data-check-update]").click()
    page.locator("[data-defer-update]").click()
    expect(page.locator("[data-update]")).to_be_hidden()
    page.locator("[data-check-update]").click()
    with page.expect_navigation():
        page.locator("[data-apply-update]").click()
    page.wait_for_function("async () => (await caches.keys()).some(k => k.startsWith('questly-static-test-v'))")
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
    site.update = False
    site.case.app.config["PWA_ENABLED"] = True


def check_session(browser, site, channel, width):
    case = site.case
    print(f"Checking {channel} at {width}px, history and drafts", flush=True)
    case.app.config.update(PARTIAL_NAVIGATION=channel, KID_PARTIAL_NAVIGATION=channel)
    case.user = case.kid
    case.kid["points"] = 80
    context = context_for(browser, viewport={"width": width, "height": 800},
                          service_workers="block", reduced_motion="reduce",
                          user_agent="QuestlyHarmony QuestlyHuaweiEmbed" if channel == "harmony" else "Chrome")
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(site.origin + "/me/")
    if channel == "harmony":
        expect(page.locator('link[rel="manifest"]')).to_have_count(0)
    expect(page.locator("main[data-partial-scope]")).to_have_count(1)
    page.evaluate("window.samePage = true")
    note = page.locator("[name=submit_note]").first
    buy = page.locator("form .btn--buy").first
    page.locator('.tabbar a[href="/me/shop"]').click()
    expect(buy).to_be_visible()
    for command, target in (("back", note), ("forward", buy), ("back", note)):
        page.evaluate(f"history.{command}()")
        expect(target).to_be_visible()
    assert page.evaluate("window.samePage")
    note.fill("读完第一章")
    context.set_offline(True)
    panel = page.locator("[data-connection]")
    expect(panel).to_be_visible()
    expect(note).not_to_be_visible()
    note.evaluate("input => input.form.requestSubmit()")
    case.kid["points"] = 90
    context.set_offline(False)
    expect(panel).not_to_be_visible()
    expect(note).to_have_value("读完第一章")
    expect(page.locator("[data-navigation-points]")).to_have_text("90")
    expect(page.locator("[data-new-records]")).to_be_visible()
    print("Checking uncertain write and GET-only retry", flush=True)
    attempts = []
    def abort_submission(route):
        attempts.append(route.request.method)
        route.abort()

    page.route("**/me/quests/*/done", abort_submission)
    note.evaluate("input => input.form.requestSubmit()")
    retry = page.locator("[data-navigation-retry]")
    expect(retry).to_be_visible()
    note.evaluate("input => input.form.requestSubmit()")
    retry.click()
    expect(note).to_have_value("")
    assert attempts == ["POST"] and not site.writes
    print("Checking cross-tab identity change", flush=True)
    case.user = case.parent
    other = context.new_page()
    other.goto(site.origin + "/parent/")
    page.bring_to_front()
    expect(page.locator(".q-overview")).to_be_visible()
    expect(note).to_have_count(0)
    assert not errors, errors
    context.close()
    case.kid["points"] = 80

    print(f"Checking parent navigation and rollback at {width}px", flush=True)
    context = context_for(browser, viewport={"width": width, "height": 800},
                          service_workers="block", reduced_motion="reduce",
                          user_agent="QuestlyHarmony QuestlyHuaweiEmbed" if channel == "harmony" else "Chrome")
    page = context.new_page()
    page.goto(site.origin + "/parent/")
    nav = ".parent-dock" if width <= 1080 else ".topnav"
    expect(page.locator(".parent-dock")).to_be_visible(visible=width <= 1080)
    page.evaluate("window.samePage = true")
    for endpoint in ("quests", "approvals", "rewards", "dashboard"):
        link = page.locator(f'{nav} [data-partial-link="parent.{endpoint}"]')
        link.click()
        expect(link).to_have_attribute("aria-current", "page")
    assert page.evaluate("window.samePage")
    if width <= 1080:
        more = page.locator("[data-dock-more]")
        more.click()
        expect(page.locator(".topnav")).to_be_visible()
        page.keyboard.press("Escape")
        expect(more).to_be_focused()
        expect(page.locator(".topnav")).to_be_hidden()
    page.locator('[data-adjust="minus"]').click()
    amount = page.locator('.q-dialog [name="amount"]')
    amount.fill("12")
    context.set_offline(True)
    expect(page.locator("[data-connection]")).to_be_visible()
    context.set_offline(False)
    expect(amount).to_be_visible()
    expect(amount).to_have_value("12")
    page.keyboard.press("Escape")
    case.app.config.update(QUESTLY_UI="classic_only", PARTIAL_NAVIGATION="off",
                           KID_PARTIAL_NAVIGATION="off", PARTIAL_FORMS=False)
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    expect(page.locator("body[data-family-layout]")).to_have_count(0)
    expect(page.locator(".parent-dock, main[data-partial-scope]")).to_have_count(0)
    expect(page.locator(".topbar")).to_be_visible()
    assert not site.writes
    context.close()
    case.app.config.update(QUESTLY_UI="modern", PARTIAL_FORMS=True)


def check_install(browser, site):
    # Use only a disposable Linux runner and the test browser's temporary profile.
    print("Checking Chrome PWA installation and app window", flush=True)
    cdp = browser.new_browser_cdp_session()
    app = {"manifestId": site.origin + "/"}
    # The manifest ID and launch path are stable. The root redirects by role,
    # so the install URL must be a document that directly serves the manifest link.
    document = site.origin + "/parent/settings"
    cdp.send("PWA.install", dict(app, installUrlOrBundleUrl=document))
    try:
        cdp.send("PWA.changeAppUserSettings", dict(app, displayMode="standalone"))
        site.install_probe = True
        target = cdp.send("PWA.launch", app)
        assert site.standalone.wait(10), cdp.send("Target.getTargetInfo", target)
        print("Verified installed standalone family dashboard", flush=True)
    finally:
        site.install_probe = False
        cdp.send("PWA.uninstall", app)
        cdp.detach()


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
            for width in (360, 390, 768, 1280):
                for channel in ("web", "harmony"):
                    check_session(browser, site, channel, width)
            browser.close()
            if os.getenv("GITHUB_ACTIONS") == "true" and os.getenv("RUNNER_ENVIRONMENT") == "github-hosted":
                # Exercise a real desktop window under Xvfb instead of headless tab presentation.
                desktop = playwright.chromium.launch(channel="chrome", headless=False)
                try:
                    check_install(desktop, site)
                finally:
                    desktop.close()
    finally:
        if site:
            site.stop()
        case.doCleanups()


if __name__ == "__main__":
    run()
