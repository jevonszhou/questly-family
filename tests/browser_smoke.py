"""Run explicitly with Playwright and Chrome. All requests use a synthetic family."""
import sys
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_review_feedback import ReviewTests


def run():
    case = ReviewTests()
    try:
        case.setUp()
        case.catalog_fixture()

        def serve(route):
            target = urlsplit(route.request.url)
            if target.hostname != "questly.test" or route.request.method != "GET":
                route.abort()
                return
            response = case.client.get(target.path, query_string=target.query, headers={
                "X-Questly-Scope": route.request.headers.get("x-questly-scope", "")})
            try:
                response.direct_passthrough = False
                route.fulfill(status=response.status_code, content_type=response.content_type,
                              body=response.get_data())
            finally:
                response.close()

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome")
            for width in (360, 390, 768, 1280):
                page = browser.new_page(viewport={"width": width, "height": 840},
                                        service_workers="block")
                page.set_default_timeout(5000)
                errors = []
                page.on("pageerror", lambda error: errors.append(error.stack or str(error)))
                page.route("**/*", serve)
                for path in ("/parent/", "/parent/history", "/parent/data", "/membership/analysis", f"/parent/kid/{case.kid['_id']}", "/parent/quests", "/parent/rewards",
                             "/parent/family", "/parent/pet-rules", f"/parent/kid/{case.kid['_id']}/pet",
                             "/me/", "/me/shop", "/me/stuff", "/me/history", "/me/pet"):
                    print(f"Checking {path} at {width}px", flush=True)
                    case.user = case.kid if path.startswith("/me/") else case.parent
                    response = page.goto("https://questly.test" + path)
                    assert response.status == 200, response.status
                    if path == "/parent/":
                        page.locator('[data-adjust="minus"]').click()
                        expect(page.locator(".q-dialog output")).to_contain_text("剩余 70 分")
                        page.locator('.q-dialog [name="amount"]').fill("81")
                        expect(page.locator('.q-dialog button[type="submit"]')).to_be_disabled()
                        page.locator("[data-close-adjustment]").click()
                        page.locator('[data-adjust="plus"]').click()
                        expect(page.locator(".q-dialog output")).to_contain_text("剩余 90 分")
                        page.keyboard.press("Escape")
                    elif path == "/membership/analysis":
                        expect(page.locator(".report-metrics")).to_have_count(2)
                    elif path == "/parent/data":
                        page.locator(".column-picker summary").click()
                        page.locator('.column-picker [value="reason"]').uncheck()
                        page.get_by_role("button", name="查询", exact=True).click()
                        expect(page.locator(".report-table th", has_text="原因")).to_have_count(0)
                        page.locator(".report-preview summary").click()
                        expect(page.locator(".report-preview pre")).to_contain_text("积分变动")
                        expect(page.locator('[name="privacy"]')).to_have_value("masked")
                    elif path == "/me/history":
                        expect(page.locator(".report-table")).to_be_visible()
                        expect(page.locator('[name="kid_id"]')).to_have_count(0)
                        expect(page.locator('[name="format"]')).to_have_count(0)
                    elif path == "/parent/history":
                        expect(page.locator(".report-table")).to_be_visible()
                        expect(page.locator(".report-table")).to_contain_text("家长扣分")
                    elif path in ("/parent/quests", "/parent/rewards"):
                        search = page.locator("[data-query]")
                        search.fill("无匹配结果")
                        expect(page.locator("[data-item]")).to_be_hidden()
                        search.clear()
                        page.locator("[data-item] > summary").click()
                        expect(page.locator("[data-item] form")).to_be_visible()
                    elif path == "/parent/family":
                        page.locator(".q-create summary").click()
                        expect(page.locator(".q-create form")).to_be_visible()
                    elif path.endswith("/pet"):
                        page.locator("[data-species]").select_option("rabbit")
                        expect(page.locator(".q-face")).to_have_text("🐰")
                    elif path == "/me/shop":
                        expect(page.locator(".q-remaining")).to_contain_text("兑换后剩 50 分")
                    elif path == "/me/":
                        expect(page.locator(".q-companion")).to_be_visible()
                        expect(page.locator("[data-adjust]")).to_have_count(0)
                    overflow = page.evaluate("document.documentElement.scrollWidth - innerWidth")
                    if overflow > 1:
                        wide = page.evaluate("""Array.from(document.querySelectorAll("main *"))
                            .filter(n => n.getBoundingClientRect().right > innerWidth + 1)
                            .map(n => n.tagName + "." + n.className).slice(0,10)""")
                        raise AssertionError(f"Horizontal overflow: {overflow}px {wide}")
                    assert not errors, errors
                page.close()
            browser.close()
    finally:
        case.doCleanups()


if __name__ == "__main__":
    run()
