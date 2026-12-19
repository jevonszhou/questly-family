"""Shared protocol for opt-in navigation and state-changing forms."""

from hmac import compare_digest, digest

from flask import current_app, g, jsonify, redirect, render_template, request


PARENT_PAGES = (
    "parent.dashboard", "parent.quests", "parent.rewards", "parent.approvals",
    "parent.family", "parent.settings",
)
PREVIEW_PARENT_PAGES = ("parent.kid_detail", "parent.kid_pet", "billing.data_view", "parent.news")
KID_PAGES = ("kid.home", "kid.tasks", "kid.shop", "kid.stuff", "kid.pet")
FORM_ACTIONS = (
    "parent.decide_claim_route", "parent.decide_redemption_route",
    "parent.award", "parent.kid_pet", "parent.create_reward", "parent.update_reward",
    "parent.submit_for_child", "parent.create_quest", "parent.update_quest", "parent.redeem_reward",
    "kid.buy", "kid.finish_quest", "kid.tick_step", "kid.set_goal", "kid.customize_companion",
)
PARTIAL_HEADER = "X-Questly-Partial"
MAIN_SCHEMA = "main-v1"
FORM_SCHEMA = "form-v1"


def _channel_enabled(setting):
    channel = "harmony" if "QuestlyHarmony" in request.user_agent.string else "web"
    return current_app.config[setting] in (channel, "all")


def navigation_enabled():
    if request.endpoint in PARENT_PAGES:
        return _channel_enabled("PARTIAL_NAVIGATION")
    if request.endpoint in PREVIEW_PARENT_PAGES:
        return preview_layout() and _channel_enabled("PARTIAL_NAVIGATION")
    if request.endpoint == "kid.news":
        return preview_layout() and _channel_enabled("KID_PARTIAL_NAVIGATION")
    return request.endpoint in KID_PAGES and _channel_enabled("KID_PARTIAL_NAVIGATION")


def _form_requested():
    return (request.method == "POST" and request.endpoint in FORM_ACTIONS
            and request.headers.get(PARTIAL_HEADER) == FORM_SCHEMA)


def preview_layout():
    if not getattr(g, "user", None) or not getattr(g, "family_id", None):
        return False
    if request.blueprint not in {"parent", "kid", "billing"}:
        return False
    families = current_app.config["MODERN_UI_FAMILIES"]
    return families is None or str(g.family_id) in families


def member_scope():
    identity = f'{g.account_session["_id"]}:{g.family_id}:{g.user["_id"]}:{g.locale}'
    if preview_layout():
        identity += ":modern"
    return digest(current_app.secret_key.encode(), identity.encode(), "sha256").hex()


def home_binding():
    """Compare a rendered Web identity with an independently authenticated read.

    This value grants no access, is never accepted as a credential and is
    deliberately unrelated to the scope used by forms and write APIs.
    """
    config = current_app.config
    family = str(g.family_id)
    allowed = config["FAMILY_API_V1_FAMILIES"]
    modern = config["MODERN_UI_FAMILIES"]
    if (not g.user or g.user.get("role") != "parent" or not config["FAMILY_API_V1"]
            or family not in config["NATIVE_HOME_FAMILIES"] or family not in config["NATIVE_NAV_FAMILIES"]
            or (allowed is not None and family not in allowed) or (modern is not None and family not in modern)
            or config["PARTIAL_NAVIGATION"] not in ("all", "harmony")):
        return ""
    key = f'home-v1:{config["PUBLIC_ORIGIN"]}:{g.account_session["_id"]}:{g.account["_id"]}:{family}:{g.user["_id"]}:{g.locale}'
    return digest(current_app.secret_key.encode(), key.encode(), "sha256").hex()


def flow_binding(module):
    config = current_app.config
    family = str(g.family_id)
    if module not in ("tasks", "reviews", "points", "rewards") or not g.user or not config["FAMILY_API_V1"]:
        return ""
    for name in ("NATIVE_NAV_FAMILIES", f"NATIVE_{module.upper()}_FAMILIES",
                 "FAMILY_API_V1_FAMILIES", "MODERN_UI_FAMILIES"):
        if config[name] is not None and family not in config[name]:
            return ""
    setting = "KID_PARTIAL_NAVIGATION" if g.user["role"] == "kid" else "PARTIAL_NAVIGATION"
    if config[setting] not in ("all", "harmony"):
        return ""
    key = f'flow-v1:{module}:{config["PUBLIC_ORIGIN"]}:{g.account_session["_id"]}:{family}:{g.user["_id"]}:{g.locale}'
    return digest(current_app.secret_key.encode(), key.encode(), "sha256").hex()


def flow_marker():
    from .preview import selected_child
    page = {"kid.tasks": "tasks", "kid.shop": "rewards", "kid.stuff": "points",
            "parent.kid_detail": "points", "parent.approvals": "reviews",
            "parent.news": "news", "kid.news": "news", "parent.dashboard": "adjust"}.get(request.endpoint)
    if (not page or "QuestlyFlow/1" not in request.user_agent.string.split()
            or request.args.get("tab") == "history"
            or any(k not in {"kid", "show", "days"} for k in request.args)):
        return None
    binding = flow_binding({"adjust": "points", "news": "reviews"}.get(page, page))
    if binding:
        child = None if page == "reviews" and request.args.get("show") != "child" else selected_child()
        return dict(page=page, token=binding, kid=str(child["_id"]) if child else "")


def access_redirect(location, status):
    if _form_requested():
        return jsonify(schema=FORM_SCHEMA, location=location), status
    if navigation_enabled() and request.headers.get(PARTIAL_HEADER) == MAIN_SCHEMA:
        return jsonify(schema=MAIN_SCHEMA, location=location), status
    return redirect(location)


def vary_navigation(response):
    if request.endpoint in PARENT_PAGES + PREVIEW_PARENT_PAGES + KID_PAGES + ("kid.news",) + FORM_ACTIONS:
        response.vary.add(PARTIAL_HEADER)
        response.vary.add("User-Agent")
    return response


def render_navigation_page(template, **data):
    enabled = navigation_enabled()
    markers = request.user_agent.string.split()
    native_nav = (enabled and preview_layout() and str(g.family_id) in current_app.config["NATIVE_NAV_FAMILIES"]
                  and "QuestlyNav/1" in markers and any(m.startswith("QuestlyHarmony/") for m in markers))
    partial = enabled and request.headers.get(PARTIAL_HEADER) == MAIN_SCHEMA
    # Chart requests do not opt a device into page navigation or form interception.
    period_only = (not enabled and request.endpoint in {"kid.home", "kid.stuff"}
                   and not (request.endpoint == "kid.stuff" and request.args.get("tab") == "history")
                   and preview_layout())
    home_id = (home_binding() if native_nav and request.endpoint == "parent.dashboard"
               and "QuestlyHome/1" in markers else "")
    html = render_template(template, **data, partial=partial, native_nav=native_nav,
                           flow=flow_marker() if native_nav else None, home_id=home_id,
                           period_scope=member_scope() if period_only else "",
                           pilot_scope=member_scope() if enabled else "",
                           pilot_schema=MAIN_SCHEMA,
                           partial_forms=enabled and current_app.config["PARTIAL_FORMS"])
    if partial:
        return current_app.response_class(html, mimetype="application/json")
    return html


def form_unavailable(location):
    if not _form_requested():
        return None
    setting = "KID_PARTIAL_NAVIGATION" if request.blueprint == "kid" else "PARTIAL_NAVIGATION"
    received = request.headers.get("X-Questly-Scope", "").encode()
    if (not current_app.config["PARTIAL_FORMS"] or not _channel_enabled(setting)
            or not compare_digest(received, member_scope().encode())):
        return jsonify(schema=FORM_SCHEMA, location=location), 409
    return None


def form_result(location, *, accepted):
    if _form_requested():
        return jsonify(schema=FORM_SCHEMA, location=location), 200 if accepted else 422
    return redirect(location)
