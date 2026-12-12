"""Shared protocol for opt-in navigation and state-changing forms."""

from hmac import compare_digest, digest

from flask import current_app, g, jsonify, redirect, render_template, request, session


PARENT_PAGES = ("parent.dashboard", "parent.quests", "parent.rewards", "parent.approvals")
KID_PAGES = ("kid.home", "kid.shop", "kid.stuff", "kid.pet")
FORM_ACTIONS = ("parent.decide_claim_route", "parent.decide_redemption_route", "kid.buy", "kid.finish_quest")
PARTIAL_HEADER = "X-Questly-Partial"
MAIN_SCHEMA = "main-v1"
FORM_SCHEMA = "form-v1"


def pilot_family():
    raw = current_app.config["QUESTLY_PILOT_FAMILIES"].strip()
    return not raw or str(g.get("family_id")) in {v.strip() for v in raw.split(",")}


def allow_layout_choice():
    return pilot_family() and current_app.config["QUESTLY_UI"] in ("classic", "modern")


def modern_layout():
    if not allow_layout_choice():
        return False
    family = str(g.get("family_id"))
    if session.get("layout_family") == family and "family_layout" in session:
        return session["family_layout"] == "modern"
    return current_app.config["QUESTLY_UI"] == "modern"


def _channel_enabled(setting):
    channel = "harmony" if "QuestlyHarmony" in request.user_agent.string else "web"
    return pilot_family() and current_app.config[setting] in (channel, "all")


def navigation_enabled():
    if request.endpoint in PARENT_PAGES:
        return _channel_enabled("PARTIAL_NAVIGATION")
    return request.endpoint in KID_PAGES and _channel_enabled("KID_PARTIAL_NAVIGATION")


def _form_requested():
    return (request.method == "POST" and request.endpoint in FORM_ACTIONS
            and request.headers.get(PARTIAL_HEADER) == FORM_SCHEMA)


def member_scope():
    """Bind an open page to the unlocked member, family, session and language."""
    identity = repr((g.account_session["_id"], g.family_id, g.user["_id"], g.locale,
                     g.user.get("auth_version", 0), g.user["role"], g.user.get("theme"),
                     (g.get("membership") or {}).get("role"), g.get("is_family_parent"),
                     str(g.get("timezone")), modern_layout(), allow_layout_choice()))
    return digest(current_app.secret_key.encode(), identity.encode(), "sha256").hex()


def access_redirect(location, status):
    if _form_requested():
        return jsonify(schema=FORM_SCHEMA, location=location), status
    if navigation_enabled() and request.headers.get(PARTIAL_HEADER) == MAIN_SCHEMA:
        return jsonify(schema=MAIN_SCHEMA, location=location), status
    return redirect(location)


def vary_navigation(response):
    if request.endpoint in PARENT_PAGES + KID_PAGES + FORM_ACTIONS:
        response.vary.add(PARTIAL_HEADER)
        response.vary.add("User-Agent")
    return response


def render_navigation_page(template, **data):
    enabled = navigation_enabled()
    partial = enabled and request.headers.get(PARTIAL_HEADER) == MAIN_SCHEMA
    html = render_template(template, **data, partial=partial,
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
