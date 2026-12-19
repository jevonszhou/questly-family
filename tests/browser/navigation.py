"""Optional browser checks. Run from server/ with a disposable local replica set."""
import argparse
import logging
import math
import os
import secrets
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from flask import request
from playwright.sync_api import expect, sync_playwright
from werkzeug.security import generate_password_hash
from werkzeug.serving import make_server

sys.path.insert(0, str(Path.cwd()))
from app import create_app
from app.db import registry, family_db
from app.families import create_family, issue_invitation
from app.models import create_kid


@contextmanager
def fixture():
    uri = os.environ["QUESTLY_TEST_MONGO_URI"]
    if not uri.startswith("mongodb://127.0.0.1:"):
        raise RuntimeError("Use a disposable loopback MongoDB replica set")
    name = "questly_browser_" + secrets.token_hex(10)
    app = create_app(dict(TESTING=True, SECRET_KEY=secrets.token_hex(32), PUBLIC_ORIGIN="",
                          MONGO_URI=uri, MONGO_DB=name, SESSION_COOKIE_SECURE=False,
                          PARTIAL_NAVIGATION="all", KID_PARTIAL_NAVIGATION="all", PARTIAL_FORMS=True,
                          FAMILY_API_V1=False))
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    client = app.extensions["mongo_client"]
    password = secrets.token_hex(12)
    timing = {"delay": 0, "GET": 0, "POST": 0}

    @app.before_request
    def network():
        if request.headers.get("X-Questly-Partial"):
            timing[request.method] += 1
            if timing["delay"]:
                time.sleep(timing["delay"])

    with app.app_context():
        account = registry().accounts.insert_one({
            "username": "test-browser", "password_hash": generate_password_hash(password),
        }).inserted_id
        fid = create_family(account, "试点家庭", "Asia/Shanghai", "测试家长", "2026")
        issue_invitation(fid, account)
        app.config["MODERN_UI_FAMILIES"] = {str(fid)}
        registry().families.update_one({"_id": fid}, {"$set": {"analysis_policy": "free"}})
        db = family_db(fid)
        create_kid(db, "测试儿童", "🦁", "#004cb0", pin="2027", points=33,
                   actor=db.users.find_one({"role": "parent"}))
        db.rewards.insert_one({"title": "试点奖励", "emoji": "🎁", "active": True,
                               "stock_mode": "fixed", "stock": 1, "cost": 8})
        for number in range(7):
            db.quests.insert_one({"title": f"阅读课外书 20 分钟 · {number}", "emoji": "📚", "active": True,
                                  "repeat": "daily", "times_per_period": 1, "assigned_to": [],
                                  "points": 4, "subtasks": []})
    server = make_server("127.0.0.1", 0, app, threaded=True)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", password, timing, db, app
    finally:
        server.shutdown()
        server.server_close()
        worker.join()
        client.drop_database(name + "_f_" + str(fid))
        client.drop_database(name)
        client.close()


def new_context(browser, harmony, width):
    context = browser.new_context(
        viewport={"width": width, "height": 812}, locale="zh-CN",
        user_agent="Mozilla/5.0 QuestlyHarmony/1.0.25 QuestlyHuaweiEmbed" if harmony else None,
    )
    context.set_default_timeout(10000)
    context.set_default_navigation_timeout(30000)
    if harmony:
        context.add_init_script("""document.addEventListener("DOMContentLoaded", () => {
          document.documentElement.style.setProperty("--status-inset", "44px");
          document.documentElement.style.setProperty("--preview-safe-bottom", "24px");
        })""")
    return context


def login(browser, origin, password, role, harmony, width):
    context = new_context(browser, harmony, width)
    p = context.new_page()
    p.on("pageerror", lambda error: print("PAGE ERROR", error))
    p.goto(origin + "/login", wait_until="domcontentloaded")
    p.fill("[name=identity]", "test-browser")
    p.fill("[name=password]", password)
    p.click('form[action="/login"] button[type=submit]')
    p.locator(".picker").filter(has_text="测试家长" if role == "parent" else "测试儿童").click()
    p.evaluate("""pin => { document.querySelector('#pin-value').value=pin;
        document.querySelector('#pinform').requestSubmit(); }""", "2026" if role == "parent" else "2027")
    p.wait_for_selector(f'main[data-partial-shell="{role}"]')
    p.evaluate("window.originalBar=document.querySelector('.preview-bottom')")
    return p


def percentile(samples, fraction):
    return round(sorted(samples)[math.ceil(fraction * len(samples)) - 1], 1)


# The double rAF records a rendering opportunity with visible feedback, not physical panel latency.
CLICK = """([key,taps]) => new Promise((resolve,reject) => {
    const nav=document.querySelector('.preview-bottom');
    const a=document.querySelector('nav [data-preview-key="'+key+'"]');
    const main=document.querySelector("main");
    const previousContent = main.firstElementChild;
    const timer=setTimeout(()=>reject(Error('Navigation timeout: '+key)),5000);
    let feedback;
    main.addEventListener("questly:content",()=>{
        const commit=performance.now()-start;
        requestAnimationFrame(async ()=>{
            await Promise.all(main.getAnimations().map(a=>a.finished.catch(()=>{})));
            clearTimeout(timer);
            if(window.originalBar!==nav || !a.matches('[aria-current=page]')) reject(Error('Wrong navigation'));
            const finish = performance.now()-start;
            resolve([feedback, commit, finish - commit, finish]);
        });
    },{once:true});
    const start=performance.now();
    for(let i=0;i<taps;i++) a.click();
    if(main.inert || !main.hasAttribute("aria-busy") || main.firstElementChild!==previousContent)
        reject(Error("Current page blocked or removed before the response"));
    requestAnimationFrame(()=>requestAnimationFrame(()=>feedback=performance.now()-start));
})"""


def benchmark(p, timing, options, label):
    repeats, delay = options.repeat, options.delay
    starts = {key: p.locator(f'.preview-nav [data-preview-key="{key}"]').evaluate('el=>el.href')
              for key in ("home", "tasks")}
    samples = {"home": [], "tasks": []}
    timing["delay"] = delay
    begin = timing["GET"]
    for _ in range(repeats):
        for source, key in (("home", "tasks"), ("tasks", "home")):
            if not options.cold:
                samples[key].append(p.evaluate(CLICK, [key, 1]))
                continue
            # New browser cache and document for each sample. Retain only the test login.
            context = new_context(p.context.browser, options.harmony, options.width)
            try:
                context.add_cookies(p.context.cookies())
                tab = context.new_page()
                tab.goto(starts[source])
                tab.evaluate("window.originalBar=document.querySelector('.preview-bottom')")
                wait_page(tab, source)
                samples[key].append(tab.evaluate(CLICK, [key, 1]))
            finally:
                context.close()
    timing["delay"] = 0
    assert timing["GET"] - begin == repeats * 2
    for key, values in samples.items():
        metrics = [[percentile(col, q) for q in (.5, .95)] for col in zip(*values)]
        print(label, key, "first" if options.cold else "repeat", "delay", delay, "n", repeats,
              "next-paint/commit/fade-in/finish P50,P95 ms", metrics, flush=True)
        assert metrics[0][1] <= 250


def wait_page(page, key):
    page.wait_for_function("""key => document.querySelector('nav [data-preview-key="'+key+'"][aria-current=page]')
        && !document.querySelector("main").hasAttribute("aria-busy")""", arg=key)
    assert page.evaluate("window.originalBar === document.querySelector('.preview-bottom')")


def choose(page, key):
    page.locator(f'.preview-nav [data-preview-key="{key}"]').evaluate("link => link.click()")
    wait_page(page, key)


def repeated_dialog_close(p, dialog_id):
    trigger = p.locator(f'button[data-preview-dialog="{dialog_id}"]:visible').first
    dialog = p.locator(f"#{dialog_id}")
    close = dialog.locator('form[method="dialog"] button')
    for _ in range(3):
        trigger.click()
        dialog.wait_for(state="visible")
        assert close.is_enabled(), f"{dialog_id} close button disabled after reopening"
        close.click()
        dialog.wait_for(state="hidden")


def pick_filter(p, selector, value):
    """Exercise the native popup, including Chromium's click after change."""
    picker = p.locator(selector)
    name = picker.get_attribute("name")
    if p.context.browser.browser_type.name == "chromium":
        steps = picker.evaluate("""(el, value) =>
            Array.from(el.options).findIndex(o => o.value === value) - el.selectedIndex""", value)
        picker.click()
        for _ in range(abs(steps)):
            p.keyboard.press("ArrowDown" if steps > 0 else "ArrowUp")
        p.keyboard.press("Enter")
    else:
        picker.select_option(value)
        picker.dispatch_event("click")
    p.wait_for_function("""([key, value]) =>
        new URL(location.href).searchParams.get(key) === value &&
        !document.querySelector('main[aria-busy=true]')""", arg=[name, value])
    assert picker.input_value() == value


def data_filters(p, timing):
    choose(p, "data")
    selector = ".data-table-filter select"
    picker = p.locator(selector)
    p.evaluate("window.filterPicker = document.querySelector('.data-table-filter select')")
    for key, column, content in [
        ("applications", "申请说明", "暂无数据"), ("tasks", "周期", "阅读课外书"),
        ("rewards", "已启用", "试点奖励"), ("ledger", "积分变动", "初始积分"),
        ("children", "宠物名称", "测试儿童"),
    ]:
        pick_filter(p, selector, key)
        assert column in p.locator(".table thead").inner_text()
        assert content in p.locator(".table tbody").inner_text()
        assert p.locator(".data-columns [name=table]").input_value() == key
        assert f"/{key}.csv?" in p.locator(".data-toolbar a[download]").get_attribute("href")
        assert p.locator(".table th").count() == int(p.locator(".column-count span").inner_text())
    assert p.evaluate("filterPicker === document.querySelector('.data-table-filter select')")
    timing["delay"] = .4
    try:
        # A different action really does cancel the read. Do not leave the new label on old rows.
        picker.select_option("tasks")
        p.locator(".data-columns summary").click()
        assert picker.input_value() == "children"
        p.locator(".data-columns summary").click()
        picker.select_option("applications")
        picker.select_option("rewards")
        picker.select_option("tasks")
        p.wait_for_function("new URL(location.href).searchParams.get('table') === 'tasks'")
        assert p.locator(".table tbody tr").count() == 7
        assert "阅读课外书" in p.locator(".table tbody").inner_text()
    finally:
        timing["delay"] = 0
    print("Data filters, columns, exports, cancellation and rapid updates OK")


def invitation_filters(browser, origin, app, password):
    app.config.update(OPS_PASSWORD_HASH=generate_password_hash(password), OPS_ROLE="admin",
                      OPS_TOTP_SECRET="test-only")
    context = new_context(browser, False, 1280)
    p = context.new_page()
    p.goto(origin + "/ops/login", wait_until="domcontentloaded")
    p.fill("[name=password]", password)
    p.fill("[name=code]", "123456")
    with patch("app.views.ops._totp_step", return_value=1):
        p.click(".ops-signin button")
        p.wait_for_url(origin + "/ops", wait_until="domcontentloaded")
    p.goto(origin + "/ops?section=invitations", wait_until="domcontentloaded")
    pick_filter(p, "select[name=state]", "used")
    assert "暂无匹配的邀请" in p.locator("tbody").inner_text()
    pick_filter(p, "select[name=state]", "open")
    assert "待使用" in p.locator("tbody").inner_text()
    context.close()
    print("Invitation filters OK")


def local_options(p, role, timing):
    choose(p, "wallet")
    p.evaluate("""() => {
        window.walletHero = document.querySelector('.hero');
        window.walletPeriod = document.querySelector('[data-wallet-period] select');
    }""")
    pick_filter(p, "[data-wallet-period] select", "30")
    assert p.evaluate("""walletHero === document.querySelector('.hero')
        && walletPeriod === document.querySelector('[data-wallet-period] select')""")
    # Check keyboard navigation on the freshly replaced month view.
    dots = p.locator(".plot .dot")
    assert dots.count() == 30
    dots.last.focus()
    for key, index in (("Home", 0), ("ArrowRight", 1), ("End", 29), ("ArrowLeft", 28)):
        p.keyboard.press(key)
        assert dots.nth(index).evaluate("el => el === document.activeElement")
        assert dots.nth(index).locator("span").is_visible()
    p.keyboard.press("Escape")
    assert not p.locator(".plot .dot span:visible").count()
    choose(p, "history")
    pick_filter(p, "#history-filter", "quest")
    assert "没有符合条件的记录" in p.locator("main").inner_text()
    pick_filter(p, "#history-filter", "opening_balance")
    assert "初始积分" in p.locator("main").inner_text()
    print(role, "History filters OK")
    if role == "parent":
        choose(p, "gift")
        assert p.locator("header [data-preview-approval-dot]").count() == 1
        assert p.locator("header [data-navigation-unread]").count() == 1
        assert not p.locator("#preview-role a[href*='/news']").count()
        p.locator(".redeem-button").first.click()
        dialog = p.locator(".reward-checkout[open]")
        assert "测试儿童" in dialog.inner_text()
        dialog.locator(".outline").click()
        data_filters(p, timing)
    choose(p, "home")


def compatibility(p, timing, role, harmony):
    trigger = p.locator("header button.mode")
    options = p.locator("#preview-role")
    for _ in range(3):
        trigger.click()
        options.wait_for(state="visible")
        assert not p.locator("dialog[open]").count()
        p.keyboard.press("Escape")
        options.wait_for(state="hidden")
    if role == "parent":
        repeated_dialog_close(p, "preview-points-add")
    local_options(p, role, timing)
    before = timing["GET"]
    timing["delay"] = .2
    p.evaluate(CLICK, ["tasks", 5])
    timing["delay"] = 0
    assert timing["GET"] == before + 1
    print(role, "five taps => one GET")
    p.evaluate("""() => { const a=k=>document.querySelector('nav [data-preview-key="'+k+'"]');
        a('home').click(); a('gift').click(); }""")
    wait_page(p, "gift")
    p.go_back()
    wait_page(p, "tasks")
    p.go_forward()
    wait_page(p, "gift")
    # Suspending aborts an obsolete read and leaves the current page available.
    timing["delay"] = 1.5
    try:
        with p.expect_request(lambda req: req.headers.get("x-questly-partial") == "main-v1"):
            p.evaluate("document.querySelector('nav [data-preview-key=tasks]').click()")
        p.wait_for_selector("[data-navigation-cancel]:visible")
        assert p.locator(".partial-navigation-status.is-reading").evaluate("""panel => {
            const rect = panel.getBoundingClientRect();
            return Math.abs(rect.left + rect.width / 2 - innerWidth / 2) < 1
                && Math.abs(rect.top + rect.height / 2 - innerHeight / 2) < 1;
        }"""), "Loading prompt must be centered in the viewport"
        assert p.evaluate("!document.querySelector('main').inert && getComputedStyle(document.querySelector('main')).opacity === '1'")
    finally:
        timing["delay"] = 0
    resume(p)
    p.wait_for_selector("[data-navigation-cancel]", state="hidden")
    wait_page(p, "gift")
    # An interrupted entrance animation must not delay the next navigation.
    p.evaluate("""() => {
        const main = document.querySelector("main");
        const animate = main.animate.bind(main);
        main.animate = (...args) => {
            const effect = animate(...args);
            effect.pause();
            return effect;
        };
        document.querySelector('nav [data-preview-key="tasks"]').click();
    }""")
    wait_page(p, "tasks")
    resume(p)
    assert p.evaluate("!document.querySelector('main').inert")
    choose(p, "gift")
    wait_page(p, "gift")
    p.evaluate("document.querySelector('main').animate = undefined")
    choose(p, "tasks")
    p.evaluate("delete document.querySelector('main').animate")
    p.emulate_media(reduced_motion="reduce")
    choose(p, "home")
    for width, height in [(320, 640), (360, 780), (390, 844), (680, 400), (681, 440),
                          (768, 1024), (1024, 768), (1280, 800), (1440, 900)]:
        p.set_viewport_size({"width": width, "height": height})
        for key in ("tasks", "home"):
            choose(p, key)
            dims = p.evaluate("""async () => {
                const frame=()=>new Promise(r=>requestAnimationFrame(r));
                await frame(); await frame();
                scrollTo(0,document.body.scrollHeight); await frame();
                const bar=document.querySelector('.preview-bottom').getBoundingClientRect();
                const header=document.querySelector('.preview-header').getBoundingClientRect();
                const bottom=document.querySelector("main").getBoundingClientRect().bottom;
                const gap=bar.height?bar.top-bottom:innerHeight-bottom;
                return [document.documentElement.scrollWidth-innerWidth,header.top,bar.height,gap,
                        innerHeight-bar.bottom];
            }""")
            overflow, top, bar, gap, inset = dims
            if overflow > 1 or (width <= 680 and (abs(bar-56)>1 or gap < -1 or top < 0)) or (
                    width <= 680 and abs(inset - (24 if harmony else 12)) > 1) or (
                    harmony and abs(top - 44) > 1):
                raise AssertionError((role, key, width, dims))
    # The browser toolbar and full-screen mode can change both viewport height and bottom inset.
    for height, safe in [(740, 24), (812, 0), (844, 34), (740, 24)]:
        p.set_viewport_size({"width": 390, "height": height})
        offset = p.evaluate("""async safe => {
            document.documentElement.style.setProperty("--preview-safe-bottom", safe + "px");
            await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
            return innerHeight - document.querySelector(".preview-bottom").getBoundingClientRect().bottom;
        }""", safe)
        expected = max(8, safe) if harmony else 12
        assert abs(offset - expected) < 1, (role, harmony, height, safe, offset)
    if not harmony:
        p.evaluate('document.documentElement.style.removeProperty("--preview-safe-bottom")')
    print(role, "9 sizes + toolbar and safe insets + fast navigation + history OK")
    p.set_viewport_size({"width": 390, "height": 844})
    for key in (["family", "pending", "data", "settings"] if role == "parent" else ["wallet", "pet"]):
        choose(p, key)
        assert p.evaluate("document.documentElement.scrollWidth<=innerWidth+1"), (role, key)
    # Simulate a disconnected GET and a network reconnect without reloading the shell.
    p.route("**/*", lambda route: route.abort() if route.request.headers.get("x-questly-partial") else route.continue_())
    p.locator('.preview-bottom [data-preview-key=tasks]').click()
    p.wait_for_selector('[data-navigation-retry]:visible')
    assert p.evaluate("!document.querySelector('main').inert")
    p.unroute("**/*")
    p.evaluate("dispatchEvent(new Event('online'))")
    wait_page(p, "tasks")
    print(role, "offline and reconnect OK")
    if role == "parent":
        choose(p, "pet")
        p.locator('.pet-rules a[href*="/pet-rules"]').click()
        p.locator(".rules-panel").wait_for()
        for width, wide in ((320, False), (768, False), (1024, True), (1111, True), (1440, True)):
            p.set_viewport_size({"width": width, "height": 800})
            assert p.evaluate("""wide => {
                const box = s => document.querySelector(s).getBoundingClientRect();
                const panel = box(".rules-panel"), rate = box(".rule-numbers"), kinds = box(".rule-choices");
                const reason = box(".rules-form [name=reason]"), save = box(".rules-form .btn");
                return Math.abs(panel.width - box("main").width) < 1
                    && document.documentElement.scrollWidth <= innerWidth + 1
                    && (wide ? rate.right <= kinds.left : rate.bottom <= kinds.top)
                    && (innerWidth < 600 ? save.top >= reason.bottom : save.left >= reason.right);
            }""", wide), width
        print("Responsive pet rules OK")


def submission(p, timing, db):
    # Complete the POST on the server but discard the response at the browser boundary.
    choose(p, "gift")
    p.locator('[data-preview-dialog^=preview-buy-]').first.click()
    p.wait_for_selector('dialog[open] form[data-partial-form]')
    before = timing["POST"]

    def drop_receipt(route):
        if route.request.method == "POST":
            assert route.fetch().status == 200
            route.abort()
        else:
            route.continue_()

    p.route("**/*", drop_receipt)
    p.locator('dialog[open] [type=submit].primary').evaluate("b=>{b.click(); b.click()}")
    p.wait_for_selector("[data-navigation-retry]:visible")
    assert not p.locator("dialog[open]").count()
    p.unroute("**/*")
    p.click("[data-navigation-retry]")
    p.wait_for_selector("[data-navigation-retry]", state="hidden")
    wait_page(p, "gift")
    assert timing["POST"] == before+1
    assert db.redemptions.count_documents({"status":"pending"}) == 1
    assert db.users.find_one({"role":"kid"})["points"] == 25
    assert db.rewards.find_one()["stock"] == 0
    print("Lost POST response: one order, one debit, one stock reservation")


def resume(page):
    # Simulate background/foreground notifications without a real device lifecycle.
    page.evaluate("""() => {
        Object.defineProperty(document,'hidden',{configurable:true, value:true});
        document.dispatchEvent(new Event('visibilitychange'));
        Object.defineProperty(document,'hidden',{configurable:true, value:false});
        document.dispatchEvent(new Event('visibilitychange'));
        delete document.hidden;
    }""")


def devices(browser, origin, password, timing, db, app):
    parent = login(browser, origin, password, "parent", False, 1280)
    kid = login(browser, origin, password, "kid", True, 390)
    # The font host can stall indefinitely. Navigation must work before it replies.
    fonts = "https://fonts.googleapis.com/**"
    held = []
    parent.route(fonts, lambda route: held.append(route))
    try:
        parent.reload(wait_until="domcontentloaded", timeout=6000)
        parent.wait_for_selector("link[data-preview-fonts]", state="attached")
        parent.evaluate("window.originalBar=document.querySelector('.preview-bottom')")
        choose(parent, "pending")
        assert held, "Expected a pending font stylesheet request"
    finally:
        for route in held:
            route.fulfill(content_type="text/css", body="/* test */")
        parent.unroute(fonts)
    parent.wait_for_function("document.querySelector('[data-preview-fonts]').media === 'all'")
    print("Family navigation ready before external font response OK")
    # Let the real menu read deadline expire, then retry without replacing the shell.
    timing["delay"] = 13
    try:
        kid.locator(".preview-bottom [data-preview-key=tasks]").click()
        kid.wait_for_selector("[data-navigation-retry]:visible", timeout=16000)
        assert kid.evaluate("!document.querySelector('main').inert")
        wait_page(kid, "home")
    finally:
        timing["delay"] = 0
    kid.click("[data-navigation-retry]")
    wait_page(kid, "tasks")
    print("GET timeout and manual retry OK")
    # Start editing *after* the refresh request leaves. Release the response only then.
    requests = []
    kid.route(kid.url, lambda route: requests.append(route))
    with kid.expect_request(kid.url):
        resume(kid)
    note = kid.locator(".quest-note-editor").first
    note.locator("summary").click()
    note.locator("textarea").fill("已完成阅读")
    assert len(requests) == 1
    requests[0].continue_()
    wait_page(kid, "tasks")
    assert note.locator("textarea").input_value() == "已完成阅读"
    # Count requests at the browser. The cancelled read above can still reach
    # the server after the next resume, even though no new fetch was started.
    resume(kid)
    kid.wait_for_timeout(200)
    assert len(requests) == 1 and note.locator("textarea").input_value() == "已完成阅读"
    kid.unroute(kid.url)
    choose(kid, "home")
    choose(kid, "tasks")
    assert note.locator("textarea").is_visible()
    assert note.locator("textarea").input_value() == "已完成阅读"
    kid.locator("form[data-partial-form] button[type=submit]").first.evaluate("b=>{b.click();b.click()}")
    wait_page(kid, "tasks")
    assert db.quest_claims.count_documents({"status": "pending", "submit_note": "已完成阅读"}) == 1
    assert kid.evaluate("sessionStorage.getItem('questly:submission-notes')") is None
    resume(parent)
    wait_page(parent, "pending")
    parent.locator('[data-preview-dialog^="preview-q-"][data-preview-dialog$="-approve"]').first.click()
    parent.locator("dialog[open] textarea").fill("已收到")
    parent.locator("dialog[open] button[name=decision]").evaluate("b=>{b.click();b.click()}")
    wait_page(parent, "pending")
    resume(kid)
    wait_page(kid, "tasks")
    assert "已完成" in kid.locator(".my-tasks .row").first.inner_text()
    assert db.quest_claims.count_documents({"status":"approved", "review_note":"已收到"}) == 1
    assert db.users.find_one({"role":"kid"})["points"] == 37
    # Exercise the existing full-document fallback when the server turns off partial navigation.
    app.config["KID_PARTIAL_NAVIGATION"] = "off"
    with kid.expect_navigation():
        kid.locator(".preview-bottom [data-preview-key=home]").click()
    assert not kid.locator("main[data-partial-scope]").count()
    assert kid.locator(".preview-header").is_visible()
    kid.context.close()
    parent.context.close()
    print("Cross-device approval, draft retention, doubled submissions and feature rollback OK")


def static_cache(browser, origin):
    p = browser.new_page()
    errors = []
    p.on("pageerror", lambda exc: errors.append(str(exc)))
    p.goto(origin + "/login")
    p.evaluate("navigator.serviceWorker.register('/service-worker.js')")
    p.evaluate("navigator.serviceWorker.ready.then(()=>true)")
    p.wait_for_function("navigator.serviceWorker.controller !== null", timeout=5000)
    asset = "/static/js/partial-navigation.js?v=16"
    p.evaluate("url=>fetch(url).then(r=>r.text())", asset)
    p.wait_for_function("async url=>!!(await caches.match(url))", arg=asset)
    banner = "/static/icons/preview/meadow.avif?v=1"
    p.evaluate("url=>fetch(url).then(r=>r.arrayBuffer()).then(b=>b.byteLength)", banner)
    p.wait_for_function("async url=>!!(await caches.match(url))", arg=banner)
    assert p.evaluate("""url=>fetch(url, {headers: {Range: 'bytes=0-15'}})
                       .then(r=>r.status)""", banner) == 206
    p.evaluate("fetch('/login').then(r=>r.text())")
    assert not p.evaluate("caches.match('/login').then(Boolean)")
    p.context.set_offline(True)
    for url in [asset, banner, "/static/css/style.css?v=39", "/static/manifest.webmanifest?v=1", "/static/icons/icon-192.png?v=1"]:
        assert p.evaluate("url=>fetch(url).then(r=>r.status)", url) == 200
    p.context.set_offline(False)
    assert not errors, errors
    p.context.close()
    print("Static cache available offline, no login page in cache")


def parent_child_context(browser, origin, password, db, app, harmony, width):
    """After the single-child checks, exercise cross-child actions in the same family."""
    with app.app_context():
        first = db.users.find_one({"role": "kid"})["_id"]
        sibling = create_kid(db, "妹妹", "🐰", "#fed324", pin="2310", points=12,
                             actor=db.users.find_one({"role": "parent"}))
    p = login(browser, origin, password, "parent", harmony, width)
    p.goto(f"{origin}/parent/?kid={sibling}")
    add = p.locator('[data-preview-dialog="preview-points-add"]')
    form = p.locator("#preview-points-add form[data-points-preview]")
    add.click()
    form.locator("[name=kid_id]").select_option(str(first))
    form.locator("[name=amount]").fill("7")
    form.locator("[name=reason]").fill("旧原因")
    p.keyboard.press("Escape")
    add.click()
    expect(form.locator("[name=kid_id]")).to_have_value(str(sibling))
    expect(form.locator("[name=amount]")).to_have_value("10")
    expect(form.locator("[name=reason]")).to_have_value("")
    form.locator("[name=kid_id]").select_option(str(first))
    form.locator("[name=amount]").fill("7")
    form.locator("[name=reason]").fill("   ")
    confirm = form.locator("[data-confirm-points]")
    expect(confirm).to_have_text("给测试儿童加 7 分")
    before = db.users.find_one({"_id": first})["points"]
    confirm.click()
    expect(form.locator("[data-points-error]")).to_contain_text("原因")
    expect(form.locator("[name=amount]")).to_have_value("7")
    form.locator("[name=reason]").fill("主动帮忙")
    confirm.click()
    expect(p.locator(".hero button.kid b")).to_have_text("测试儿童")
    expect(p.locator(".hero .total strong")).to_have_text(str(before + 7))
    assert db.users.find_one({"_id": first})["points"] == before + 7
    assert db.users.find_one({"_id": sibling})["points"] == 12

    if p.locator(".preview-bottom").is_visible():
        p.locator(".preview-bottom [data-preview-menu]").click()
    p.locator("aside [data-preview-key=data]").click()
    expect(p.locator("tbody tr")).to_have_count(2)
    p.locator(".data-table-filter select").select_option("ledger")
    p.wait_for_url("**/membership/data?*table=ledger*")
    p.locator(".data-columns summary").click()
    p.locator(".data-columns input:checked").first.click()
    p.locator(".data-columns button[type=submit]").click()
    p.wait_for_url("**/membership/data?*column=*")
    bar = ".preview-bottom" if p.locator(".preview-bottom").is_visible() else "aside"
    p.locator(bar + " [data-preview-key=home]").click()
    add.click()
    expect(form.locator("[name=kid_id]")).to_have_value(str(first))
    p.keyboard.press("Escape")

    p.goto(f"{origin}/parent/quests?kid={sibling}&show=child&view=manage")
    p.locator("[data-preview-dialog=preview-quest-new]").click()
    task = p.locator("#preview-quest-new")
    choice = task.locator(f'[name=assigned_to][value="{sibling}"]')
    expect(choice).to_be_checked()
    choice.locator("..").click()
    expect(task.locator("[data-all-children]")).not_to_be_checked()
    expect(task.locator("button.btn--primary")).to_be_disabled()
    task.locator("[data-all-children]").locator("..").click()
    expect(task.locator("button.btn--primary")).to_be_enabled()
    p.context.close()
    print("Parent points, data navigation and task audience OK")


def run():
    parser = argparse.ArgumentParser()
    parser.add_argument("engine", choices=["chrome", "msedge", "firefox", "webkit"])
    parser.add_argument("--harmony", action="store_true")
    parser.add_argument("--width", type=int, default=390)
    parser.add_argument("--repeat", type=int, default=0)
    parser.add_argument("--cold", action="store_true", help="Measure the first switch in a fresh context")
    parser.add_argument("--delay", type=float, default=0)
    parser.add_argument("--compat", action="store_true")
    parser.add_argument("--devices", action="store_true")
    options = parser.parse_args()
    if options.repeat < 0 or (options.cold and not options.repeat):
        parser.error("Supply --repeat with a positive sample count for --cold")
    if options.devices and (options.compat or options.repeat):
        parser.error("Run --devices separately, as it changes data and turns off partial navigation")
    if not options.devices and not options.repeat:
        options.compat = True
    with fixture() as (origin, password, timing, db, app), sync_playwright() as pw:
        browser = (pw.chromium.launch(channel=options.engine) if options.engine in ("chrome", "msedge")
                   else getattr(pw, options.engine).launch())
        print(options.engine, browser.version, "Harmony simulation", options.harmony, options.width)
        if options.devices:
            invitation_filters(browser, origin, app, password)
            devices(browser, origin, password, timing, db, app)
            static_cache(browser, origin)
        for role in (("parent", "kid") if options.repeat or options.compat else ()):
            p = login(browser, origin, password, role, options.harmony, options.width)
            if options.repeat:
                benchmark(p, timing, options, role)
            if options.compat:
                compatibility(p, timing, role, options.harmony)
                if role == "kid":
                    submission(p, timing, db)
            p.context.close()
        if options.compat:
            parent_child_context(browser, origin, password, db, app, options.harmony, options.width)
        browser.close()


if __name__ == "__main__":
    run()
