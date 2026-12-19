"""Questly — a family points-and-rewards app.

Copyright (C) 2026 Matt Hansford

This program is free software: you can redistribute it and/or modify it under
the terms of the GNU Affero General Public License as published by the Free
Software Foundation, either version 3 of the License, or (at your option) any
later version. See the LICENSE file, or <https://www.gnu.org/licenses/>.
"""

import mimetypes
import os
from time import perf_counter
from calendar import monthrange
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flask import Flask, g, render_template, request, session
from urllib.parse import urlsplit
from markupsafe import Markup
from pymongo.errors import PyMongoError

try:  # local development convenience; in Docker the env comes from compose
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:  # pragma: no cover
    pass

from .db import get_db, init_mongo
from .models import COLORS, THEMES_BY_KEY, pending_count, theme_for
from .families import load_access
from .huawei import enabled as huawei_enabled
from .i18n import LANGUAGES, translate
from .services.quests import MAX_QUEST_NOTE_LENGTH

APP_NAME = "Questly"


def _configure_family_api(config):
    """Keep the original on/off switch. A pilot must have an explicit, valid scope."""
    from bson import ObjectId
    mode = config["FAMILY_API_V1"]
    raw = config["FAMILY_API_V1_FAMILIES"]
    ids = [item.strip().lower() for item in raw.split(",")] if raw.strip() else []
    enabled = mode is True or mode == "on"
    config["FAMILY_API_V1_FAMILIES"] = None
    if mode == "pilot" or (enabled and ids):
        enabled = bool(ids) and all(ObjectId.is_valid(item) for item in ids)
        config["FAMILY_API_V1_FAMILIES"] = frozenset(ids) if enabled else frozenset()
    config["FAMILY_API_V1"] = enabled


def _modern_ui_families(value):
    """None enables the new layout for every family. An empty set keeps the classic UI."""
    value = value.strip().lower()
    if value in ("", "all"):
        return None
    if value == "off":
        return frozenset()
    return frozenset(item.strip() for item in value.split(",") if item.strip())


def create_app(overrides=None):
    app = Flask(__name__)
    app.config.from_mapping(
        APP_NAME=APP_NAME,
        WEBSITE_ICP_NUMBER=os.environ.get("WEBSITE_ICP_NUMBER", "").strip(),
        SUPPORT_QQ_GROUP=os.environ.get("SUPPORT_QQ_GROUP", "").strip() or "1083421363",
        SUPPORT_TELEGRAM_URL=os.environ.get("SUPPORT_TELEGRAM_URL", "").strip() or "https://t.me/questlyfamily",
        SUPPORT_EMAIL=os.environ.get("SUPPORT_EMAIL", "").strip() or "jevons.zh@gmail.com",
        SECRET_KEY=os.environ.get("SECRET_KEY"),
        MONGO_URI=os.environ.get("MONGO_URI", "mongodb://localhost:27017/"),
        MONGO_DB=os.environ.get("MONGO_DB", "questly_multi"),
        MONGO_TIMEOUT_MS=int(os.environ.get("MONGO_TIMEOUT_MS", "5000")),
        TIMEZONE=os.environ.get("TZ", "Asia/Shanghai"),
        PREFERRED_LOCALE=os.environ.get("PREFERRED_LOCALE", "zh_CN"),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("SESSION_COOKIE_SECURE", "false").lower() == "true",
        PERMANENT_SESSION_LIFETIME=timedelta(days=30),
        MAX_CONTENT_LENGTH=1 * 1024 * 1024,
        PUBLIC_ORIGIN=os.environ.get("PUBLIC_ORIGIN", "").rstrip("/"),
        HUAWEI_WEB_ID=os.environ.get("HUAWEI_WEB_ID"),
        HUAWEI_WEB_SECRET=os.environ.get("HUAWEI_WEB_SECRET"),
        HUAWEI_APP_ID=os.environ.get("HUAWEI_APP_ID"),
        HUAWEI_APP_SECRET=os.environ.get("HUAWEI_APP_SECRET"),
        REQUIRE_VERIFIED_EMAIL=False,
        ACCOUNT_ONBOARDING_V2=os.environ.get("ACCOUNT_ONBOARDING_V2", "false").lower() == "true",
        MODERN_UI_FAMILIES=os.environ.get("MODERN_UI_FAMILIES", "all"),
        NATIVE_NAV_FAMILIES=os.environ.get("NATIVE_NAV_FAMILIES", ""),
        NATIVE_HOME_FAMILIES=os.environ.get("NATIVE_HOME_FAMILIES", ""),
        RELEASE_CENTER=os.environ.get("RELEASE_CENTER", "on").strip().lower() == "on",
        FAMILY_API_V1=os.environ.get("FAMILY_API_V1", "off").strip().lower(),
        FAMILY_API_V1_FAMILIES=os.environ.get("FAMILY_API_V1_FAMILIES", ""),
        PARTIAL_NAVIGATION=os.environ.get("PARTIAL_NAVIGATION", "off").strip().lower(),
        KID_PARTIAL_NAVIGATION=os.environ.get("KID_PARTIAL_NAVIGATION", "off").strip().lower(),
        PARTIAL_FORMS=os.environ.get("PARTIAL_FORMS", "false").strip().lower() == "true",
        OPS_PASSWORD_HASH=os.environ.get("OPS_PASSWORD_HASH", ""),
        OPS_TOTP_SECRET=os.environ.get("OPS_TOTP_SECRET", ""),
        OPS_ROLE=os.environ.get("OPS_ROLE", "admin"),
        OPS_OPERATOR_NAME=os.environ.get("OPS_OPERATOR_NAME", "operator"),
        SMS_DELIVERY_URL=os.environ.get("SMS_DELIVERY_URL"),
        SMS_DELIVERY_TOKEN=os.environ.get("SMS_DELIVERY_TOKEN", "").strip(),
        SMS_SIGNATURE=os.environ.get("SMS_SIGNATURE", "").strip(),
        SMS_LOGIN_TEMPLATE=os.environ.get("SMS_LOGIN_TEMPLATE", "").strip(),
        SMS_PROFILE_TEMPLATE=os.environ.get("SMS_PROFILE_TEMPLATE", "").strip(),
        EMAIL_DELIVERY_URL=os.environ.get("EMAIL_DELIVERY_URL"),
        CONTACT_DELIVERY_TOKEN=os.environ.get("CONTACT_DELIVERY_TOKEN"),
        EMAIL_SMTP_HOST=os.environ.get("EMAIL_SMTP_HOST", ""),
        EMAIL_SMTP_PORT=os.environ.get("EMAIL_SMTP_PORT", "587"),
        EMAIL_SMTP_USERNAME=os.environ.get("EMAIL_SMTP_USERNAME", ""),
        EMAIL_SMTP_PASSWORD=os.environ.get("EMAIL_SMTP_PASSWORD", ""),
        EMAIL_SMTP_FROM=os.environ.get("EMAIL_SMTP_FROM", ""),
        WECHAT_WEB_ID=os.environ.get("WECHAT_WEB_ID"),
        WECHAT_WEB_SECRET=os.environ.get("WECHAT_WEB_SECRET"),
        WECHAT_PLATFORM_NAMESPACE=os.environ.get("WECHAT_PLATFORM_NAMESPACE"),
    )
    from .wechat_pay import SETTINGS as PAYMENT_SETTINGS
    app.config.update({f"WECHAT_PAY_{name}": os.environ.get(f"WECHAT_PAY_{name}", "") for name in PAYMENT_SETTINGS})
    if overrides:
        app.config.update(overrides)
    if isinstance(app.config["MODERN_UI_FAMILIES"], str):
        app.config["MODERN_UI_FAMILIES"] = _modern_ui_families(app.config["MODERN_UI_FAMILIES"])
    for module in ("TASKS", "REVIEWS", "POINTS", "REWARDS"):
        name = f"NATIVE_{module}_FAMILIES"
        app.config.setdefault(name, os.environ.get(name, ""))
    for rollout in ("NATIVE_NAV_FAMILIES", "NATIVE_HOME_FAMILIES", "NATIVE_TASKS_FAMILIES",
                    "NATIVE_REVIEWS_FAMILIES", "NATIVE_POINTS_FAMILIES", "NATIVE_REWARDS_FAMILIES"):
        if not isinstance(app.config[rollout], str):
            continue
        from bson import ObjectId
        pilots = [item.strip() for item in app.config[rollout].split(",")]
        app.config[rollout] = frozenset(pilots) if all(ObjectId.is_valid(i) for i in pilots) else frozenset()
    _configure_family_api(app.config)
    if not app.config.get("SECRET_KEY"):
        raise RuntimeError("Set SECRET_KEY in the environment before starting Questly.")

    origin = urlsplit(app.config["PUBLIC_ORIGIN"])
    if app.config["PUBLIC_ORIGIN"] and (
        origin.scheme != "https" or not origin.hostname or origin.username or origin.password
        or origin.path or origin.query or origin.fragment
    ):
        raise RuntimeError("PUBLIC_ORIGIN must be an HTTPS origin.")
    if app.config["PUBLIC_ORIGIN"]:
        app.config["SESSION_COOKIE_SECURE"] = True
        app.config["TRUSTED_HOSTS"] = [origin.hostname]
        # Compose binds only to loopback behind one trusted proxy.
        from werkzeug.middleware.proxy_fix import ProxyFix
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)

    # Minimal Linux images do not always ship the WebP MIME mapping.
    mimetypes.add_type("image/webp", ".webp")

    # Keep icon URLs consistent across templates, the PWA manifest and the worker.
    @app.url_defaults
    def version_public_icons(endpoint, values):
        if endpoint == "static":
            name = values.get("filename", "")
            if name.startswith("icons/") or name == "manifest.webmanifest":
                values.setdefault("v", 1)

    init_mongo(app)
    _register_security(app)
    _register_context(app)
    _register_filters(app)

    from .views import api_v1, auth, billing, cloud, identities, kid, ops, parent, public

    app.register_blueprint(public.bp)
    from .views import biometric
    app.register_blueprint(auth.bp)
    app.register_blueprint(biometric.bp)
    app.register_blueprint(cloud.bp)
    app.register_blueprint(identities.bp)
    app.register_blueprint(billing.bp)
    app.register_blueprint(ops.bp)
    app.register_blueprint(kid.bp)
    app.register_blueprint(parent.bp)
    app.register_blueprint(api_v1.bp)
    from .views import releases
    app.register_blueprint(releases.bp)

    from . import cli
    cli.register(app)

    @app.errorhandler(404)
    def not_found(_e):
        return render_template("error.html", code=404,
                               message="找不到此页面。"), 404

    @app.errorhandler(500)
    def server_error(_e):
        return render_template("error.html", code=500,
                               message="服务器发生错误，请稍后重试。"), 500

    return app


# ---------------------------------------------------------------------------
# request lifecycle
# ---------------------------------------------------------------------------

def _register_security(app):
    import hmac
    import secrets
    from .views.api_v1 import family_in_scope, problem

    @app.before_request
    def family_api_route():
        if request.path != "/api/v1" and not request.path.startswith("/api/v1/"):
            return
        # Disabled requests must not renew an account, look up members or parse a form.
        if not app.config["FAMILY_API_V1"]:
            return problem(404, "not_found")
        if request.routing_exception:
            from werkzeug.exceptions import MethodNotAllowed
            if isinstance(request.routing_exception, MethodNotAllowed):
                return (*problem(405, "method_not_allowed"),
                        {"Allow": ", ".join(sorted(request.routing_exception.valid_methods or []))})
            return problem(404, "not_found")

    @app.before_request
    def time_navigation():
        if request.method == "GET" and request.headers.get("X-Questly-Partial") == "main-v1":
            g.navigation_start = perf_counter()

    app.before_request(load_access)

    @app.before_request
    def csrf_protect():
        api = request.blueprint == "api_v1"
        if api and g.account and not family_in_scope(g.family_id):
            return problem(404, "not_found")
        if request.endpoint in ("cloud.app_exchange", "billing.notify"):
            return None
        if request.method not in ("POST", "PUT", "PATCH", "DELETE"):
            return None
        sent = request.headers.get("X-CSRF-Token", "")
        if not api:
            sent = request.form.get("_csrf") or sent
        expected = session.get("_csrf", "")
        if not expected or not hmac.compare_digest(str(sent).encode(), str(expected).encode()):
            if api:
                if not g.account and request.endpoint != "api_v1.sign_in":
                    return problem(401, "sign_in_required")
                return problem(400, "invalid_csrf")
            return render_template(
                "error.html", code=400,
                message="页面已过期，请返回上一页后重试。",
            ), 400
        return None

    @app.after_request
    def security_headers(response):
        if hasattr(g, "navigation_start"):
            elapsed = (perf_counter() - g.navigation_start) * 1000
            request_id = secrets.token_hex(8)
            response.headers["Server-Timing"] = f"app;dur={elapsed:.1f}"
            response.headers["X-Questly-Request"] = request_id
            if elapsed >= 500 or response.status_code >= 400:
                app.logger.warning("navigation id=%s endpoint=%s status=%d app_ms=%.1f",
                                   request_id, request.endpoint, response.status_code, elapsed)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        if request.endpoint == "static":
            # A release changes v when it replaces an asset. Bare paths still revalidate.
            if response.status_code in (200, 304) and request.args.get("v", "").isdigit():
                response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        elif request.endpoint == "public.favicon" and response.status_code in (200, 304):
            response.headers["Cache-Control"] = "public, max-age=86400"
        else:
            response.headers["Cache-Control"] = "no-store"
        return response

    def csrf_token():
        if "_csrf" not in session:
            session["_csrf"] = secrets.token_urlsafe(32)
        return session["_csrf"]

    app.jinja_env.globals["quest_note_limit"] = MAX_QUEST_NOTE_LENGTH
    app.jinja_env.globals["csrf_token"] = csrf_token
    app.jinja_env.globals["csrf_field"] = lambda: Markup(
        f'<input type="hidden" name="_csrf" value="{csrf_token()}">'
    )
    import uuid
    app.jinja_env.globals["idempotency_field"] = lambda: Markup(
        f'<input type="hidden" name="idempotency_key" value="{uuid.uuid4().hex}">'
    )


def _register_context(app):
    from .views.helpers import harmony_client, harmony_version
    from .views.identities import sms_enabled, wechat_enabled
    from .views.partial import preview_layout
    from .views.preview import preview_context

    @app.before_request
    def apply_family_preferences():
        settings = get_db().family_settings.find_one({"_id": "family"}) if g.family_id else None
        settings = settings or {}
        g.family_name = settings.get("family_name") or app.config["APP_NAME"]
        preferred = request.cookies.get("questly_locale") or settings.get("default_locale")
        g.locale = preferred if preferred in LANGUAGES else "zh_CN"
        try:
            g.timezone = ZoneInfo(settings.get("timezone") or app.config["TIMEZONE"])
        except (ZoneInfoNotFoundError, ValueError):
            g.timezone = timezone.utc

    @app.context_processor
    def inject():
        approvals = 0
        unread = 0
        family_name = getattr(g, "family_name", None)
        user = getattr(g, "user", None)
        if user:
            try:
                from .notify import unread_count
                unread = unread_count(get_db(), user["_id"])
                if user["role"] == "parent":
                    approvals = pending_count(get_db())
            except Exception:
                pass
        return {
            "app_name": app.config["APP_NAME"],
            # An expired CSRF token can render an error before family preferences load.
            **(preview_context() if hasattr(g, "timezone") and preview_layout() else {}),
            "family_name": family_name or app.config["APP_NAME"],
            "locale": getattr(g, "locale", "zh_CN"),
            "languages": LANGUAGES,
            "_": translate,
            "celebrate": session.pop("celebrate", None),
            "current_user": getattr(g, "user", None),
            "approvals_waiting": approvals,
            "unread_news": unread,
            "palette": COLORS,
            "site_theme": THEMES_BY_KEY.get(request.cookies.get("questly_theme")) or theme_for(user),
            "huawei_web_enabled": huawei_enabled("WEB"),
            "family_owner": getattr(g, "is_family_parent", False),
            "sms_enabled": sms_enabled(),
            "wechat_web_enabled": wechat_enabled(),
            "harmony_client": harmony_client(),
            "harmony_version": harmony_version(),
        }


def _relative_time(local, reference, zh):
    """Count elapsed minutes in UTC and calendar days/months in the family's zone."""
    def quantity(n, cn, en):
        return f"{n} {cn}前" if zh else f"{n} {en}{'s' if n != 1 else ''} ago"

    timed = isinstance(local, datetime)
    today = reference.date()
    day = local.date() if timed else local
    months = (today.year - day.year) * 12 + today.month - day.month
    anniversary = min(day.day, monthrange(today.year, today.month)[1])
    seconds = (reference.astimezone(timezone.utc) - local.astimezone(timezone.utc)).total_seconds() if timed else 0
    if seconds < 0 or day > today or months > 36 or (months == 36 and today.day > anniversary):
        pattern = "%Y年%m月%d日" if zh else "%d %b %Y"
        return local.strftime(pattern + (" %H:%M" if timed else ""))
    if timed and seconds < 3600:
        if seconds < 60:
            return "刚刚" if zh else "just now"
        return quantity(int(seconds // 60), "分钟", "minute")
    days = (today - day).days
    if days == 0:
        return "今天" if zh else "today"
    if days == 1:
        return "昨天" if zh else "yesterday"
    if days < 7:
        return quantity(days, "天", "day")
    if today.day < anniversary:
        months -= 1
    if months == 0:
        return quantity(days // 7, "周", "week")
    if months < 12:
        return quantity(months, "个月", "month")
    return quantity(months // 12, "年", "year")


def _register_filters(app):
    try:
        tz = ZoneInfo(app.config["TIMEZONE"])
    except (ZoneInfoNotFoundError, ValueError):
        tz = timezone.utc

    def as_local(value):
        if not isinstance(value, datetime):
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(getattr(g, "timezone", tz))

    @app.template_filter("absolute_datetime")
    def absolute_datetime(value):
        local = as_local(value)
        if not local:
            return ""
        return local.strftime("%Y年%m月%d日 %H:%M" if getattr(g, "locale", "zh_CN") == "zh_CN"
                              else "%d %b %Y %H:%M")

    @app.template_filter("datetime")
    @app.template_filter("ago")
    def fmt_datetime(value):
        local = as_local(value) if isinstance(value, datetime) else value
        if not isinstance(local, date):
            return ""
        if "display_now" not in g:
            g.display_now = datetime.now(getattr(g, "timezone", tz))
        return _relative_time(local, g.display_now, getattr(g, "locale", "zh_CN") == "zh_CN")

    @app.template_filter("signed")
    def fmt_signed(value):
        value = int(value or 0)
        return f"+{value}" if value > 0 else str(value)

    app.jinja_env.globals["local_now"] = lambda: datetime.now(getattr(g, "timezone", tz))

    def greeting():
        hour = datetime.now(getattr(g, "timezone", tz)).hour
        if getattr(g, "locale", "zh_CN") == "zh_CN":
            if hour < 12:
                return "早上好"
            if hour < 17:
                return "下午好"
            return "晚上好"
        if hour < 12:
            return "Good morning"
        if hour < 17:
            return "Good afternoon"
        return "Good evening"

    app.jinja_env.globals["greeting"] = greeting

    from .notify import EVENTS
    app.jinja_env.globals["event_icon"] = (
        lambda e: EVENTS.get(e, {}).get("icon", "\U0001f514"))
