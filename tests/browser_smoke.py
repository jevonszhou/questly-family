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
        case.dashboard_fixture(allowed=True)
        case.sample_history()

        def serve(route):
            target = urlsplit(route.request.url)
            if target.hostname != "questly.test" or route.request.method != "GET":
                route.abort()
                return
            response = case.client.get(target.path, query_string=target.query)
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
                for path in ("/parent/", "/parent/history", "/me/"):
                    print(f"Checking {path} at {width}px", flush=True)
                    case.user = case.kid if path == "/me/" else case.parent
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
                    elif path == "/parent/history":
                        expect(page.locator(".report-table")).to_be_visible()
                        expect(page.locator(".report-table")).to_contain_text("家长扣分")
                    else:
                        expect(page.locator(".q-companion")).to_be_visible()
                        expect(page.locator("[data-adjust]")).to_have_count(0)
                    overflow = page.evaluate("document.documentElement.scrollWidth - innerWidth")
                    assert overflow <= 1, f"Horizontal overflow: {overflow}px"
                    assert not errors, errors
                page.close()
            browser.close()
    finally:
        case.doCleanups()


if __name__ == "__main__":
    run()
