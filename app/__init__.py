"""Questly — a family points-and-rewards app.

Copyright (C) 2026 Matt Hansford

This program is free software: you can redistribute it and/or modify it under
the terms of the GNU Affero General Public License as published by the Free
Software Foundation, either version 3 of the License, or (at your option) any
later version. See the LICENSE file, or <https://www.gnu.org/licenses/>.
"""

import os
from datetime import datetime, timedelta, timezone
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
from .models import COLORS, pending_count
from .families import load_access
from .huawei import enabled as huawei_enabled
from .i18n import LANGUAGES, translate

APP_NAME = "Questly"


def create_app(overrides=None):
    app = Flask(__name__)
    app.config.from_mapping(
        APP_NAME=APP_NAME,
        PWA_ENABLED=os.environ.get("PWA_ENABLED", "true").lower() == "true",
        QUESTLY_UI=os.environ.get("QUESTLY_UI", "classic").strip().lower(),
        QUESTLY_PILOT_FAMILIES=os.environ.get("QUESTLY_PILOT_FAMILIES", ""),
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
        PARTIAL_NAVIGATION=os.environ.get("PARTIAL_NAVIGATION", "off").strip().lower(),
        KID_PARTIAL_NAVIGATION=os.environ.get("KID_PARTIAL_NAVIGATION", "off").strip().lower(),
        PARTIAL_FORMS=os.environ.get("PARTIAL_FORMS", "false").strip().lower() == "true",
        OPS_PASSWORD_HASH=os.environ.get("OPS_PASSWORD_HASH", ""),
        OPS_TOTP_SECRET=os.environ.get("OPS_TOTP_SECRET", ""),
        OPS_ROLE=os.environ.get("OPS_ROLE", "admin"),
        OPS_OPERATOR_NAME=os.environ.get("OPS_OPERATOR_NAME", "operator"),
        SMS_DELIVERY_URL=os.environ.get("SMS_DELIVERY_URL"),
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

    init_mongo(app)
    _register_security(app)
    _register_context(app)
    _register_filters(app)

    from .views import api_v1, auth, billing, cloud, identities, kid, ops, parent, public, reports

    app.register_blueprint(api_v1.bp)
    app.register_blueprint(public.bp)
    app.register_blueprint(auth.bp)
    app.register_blueprint(cloud.bp)
    app.register_blueprint(identities.bp)
    app.register_blueprint(billing.bp)
    app.register_blueprint(ops.bp)
    app.register_blueprint(kid.bp)
    app.register_blueprint(parent.bp)
    app.register_blueprint(reports.bp)

    from . import cli
    cli.register(app)

    @app.errorhandler(405)
    def wrong_method(error):
        if request.path.startswith("/api/v1/"):
            return {"error": "请求方法无效。", "status": 405}, 405
        return error

    @app.errorhandler(404)
    def not_found(_e):
        if request.path.startswith("/api/v1/"):
            return {"error": "找不到接口。", "status": 404}, 404
        return render_template("error.html", code=404,
                               message="找不到此页面。"), 404

    @app.errorhandler(500)
    def server_error(_e):
        if request.path.startswith("/api/v1/"):
            return {"error": "服务器发生错误，请先核对操作结果。", "status": 500}, 500
        return render_template("error.html", code=500,
                               message="服务器发生错误，请稍后重试。"), 500

    return app


# ---------------------------------------------------------------------------
# request lifecycle
# ---------------------------------------------------------------------------

def _register_security(app):
    import hmac
    import secrets

    app.before_request(load_access)

    @app.before_request
    def csrf_protect():
        # API mutations never accept cookie identity. The blueprint checks device tokens.
        if request.blueprint == "api_v1":
            return None
        if request.endpoint in ("cloud.app_exchange", "billing.notify"):
            return None
        if request.method not in ("POST", "PUT", "PATCH", "DELETE"):
            return None
        sent = request.form.get("_csrf") or request.headers.get("X-CSRF-Token", "")
        expected = session.get("_csrf", "")
        if not expected or not hmac.compare_digest(str(sent), str(expected)):
            return render_template(
                "error.html", code=400,
                message="页面已过期，请返回上一页后重试。",
            ), 400
        return None

    @app.after_request
    def security_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        if request.path.startswith("/api/v1/") or (request.endpoint and not request.endpoint.startswith("static")):
            response.headers["Cache-Control"] = "no-store"
        return response

    def csrf_token():
        if "_csrf" not in session:
            session["_csrf"] = secrets.token_urlsafe(32)
        return session["_csrf"]

    def csrf_field():
        from .views.partial import member_scope
        field = f'<input type="hidden" name="_csrf" value="{csrf_token()}">'
        if g.get("user") and g.get("account_session") and g.get("locale"):
            field += f'<input type="hidden" name="_member_scope" value="{member_scope()}">'
        return Markup(field)

    app.jinja_env.globals["csrf_token"] = csrf_token
    app.jinja_env.globals["csrf_field"] = csrf_field
    import uuid
    app.jinja_env.globals["idempotency_field"] = lambda: Markup(
        f'<input type="hidden" name="idempotency_key" value="{uuid.uuid4().hex}">'
    )


def _register_context(app):
    from .views.identities import sms_enabled, wechat_enabled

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

    @app.before_request
    def verify_member_form():
        from hmac import compare_digest
        from .views.partial import FORM_ACTIONS, FORM_SCHEMA, PARTIAL_HEADER, member_scope
        protected = FORM_ACTIONS + ("parent.award", "parent.update_quest", "kid.tick_step",
                                    "reports.export_history", "parent.create_quest", "parent.create_reward",
                                    "parent.update_reward", "parent.add_kid", "parent.update_kid",
                                    "parent.update_parent_access", "parent.kid_pet", "parent.pet_rules",
                                    "kid.customize_companion", "kid.set_goal", "kid.choose_theme",
                                    "parent.settings", "parent.layout")
        if request.method != "POST" or request.endpoint not in protected or not g.get("user"):
            return None
        sent = request.form.get("_member_scope", "").encode()
        if g.get("account_session") and compare_digest(sent, member_scope().encode()):
            return None
        if request.headers.get(PARTIAL_HEADER) == FORM_SCHEMA:
            return {"schema": FORM_SCHEMA, "location": "/"}, 409
        return render_template("error.html", code=409,
                               message="操作页面已失效，请刷新并确认当前家庭和成员后重试。"), 409

    @app.context_processor
    def inject():
        from .views.partial import allow_layout_choice, member_scope, modern_layout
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
            "modern": modern_layout(),
            "layout_choice": allow_layout_choice(),
            "page_scope": member_scope() if user and g.get("account_session") and g.get("locale") else "",
            "family_name": family_name or app.config["APP_NAME"],
            "locale": getattr(g, "locale", "zh_CN"),
            "languages": LANGUAGES,
            "_": translate,
            "celebrate": session.pop("celebrate", None),
            "current_user": getattr(g, "user", None),
            "approvals_waiting": approvals,
            "unread_news": unread,
            "palette": COLORS,
            "huawei_web_enabled": huawei_enabled("WEB"),
            "family_owner": getattr(g, "is_family_parent", False),
            "sms_enabled": sms_enabled(),
            "wechat_web_enabled": wechat_enabled(),
            "harmony_client": "QuestlyHarmony" in request.user_agent.string,
        }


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

    @app.template_filter("datetime")
    def fmt_datetime(value):
        local = as_local(value)
        if not local:
            return ""
        if getattr(g, "locale", "zh_CN") == "zh_CN":
            return local.strftime("%Y年%m月%d日 %H:%M")
        return local.strftime("%d %b, %I:%M%p").lstrip("0").replace("AM", "am").replace("PM", "pm")

    @app.template_filter("ago")
    def fmt_ago(value):
        local = as_local(value)
        if not local:
            return ""
        delta = datetime.now(getattr(g, "timezone", tz)) - local
        secs = int(delta.total_seconds())
        zh = getattr(g, "locale", "zh_CN") == "zh_CN"
        if secs < 60:
            return "刚刚" if zh else "just now"
        if secs < 3600:
            mins = secs // 60
            return f"{mins} 分钟前" if zh else f"{mins} min{'s' if mins > 1 else ''} ago"
        if secs < 86400:
            hrs = secs // 3600
            return f"{hrs} 小时前" if zh else f"{hrs} hour{'s' if hrs > 1 else ''} ago"
        days = secs // 86400
        if days < 7:
            return f"{days} 天前" if zh else f"{days} day{'s' if days > 1 else ''} ago"
        if zh:
            return local.strftime("%m月%d日")
        return local.strftime("%d %b").lstrip("0")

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
