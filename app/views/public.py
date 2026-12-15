import os
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flask import (Blueprint, abort, current_app, flash, g, jsonify, redirect, request,
                   render_template, send_from_directory, url_for)

from ..billing import feature_enabled
from ..db import family_db, get_db, registry
from ..families import (OPEN_FAMILY, archived_families, create_family, join_family,
                        leave_family, managed_parent, profile_ready, restore_family, token_key, valid_pin, visible_members)
from ..models import now, oid
from .auth import _rate_limited, account_destination
from ..i18n import LANGUAGES
from .helpers import safe_next

bp = Blueprint("public", __name__)


@bp.get("/privacy")
def privacy():
    return render_template("privacy.html")


@bp.post("/language")
def language():
    locale = request.form.get("locale", "")
    if locale and locale not in LANGUAGES:
        return "Invalid language", 400
    response = redirect(safe_next(url_for("public.index")))
    if locale:
        response.set_cookie("questly_locale", locale, max_age=365 * 24 * 60 * 60,
                            httponly=True, samesite="Lax",
                            secure=current_app.config["SESSION_COOKIE_SECURE"])
    else:
        response.delete_cookie("questly_locale")
    return response


@bp.get("/")
def index():
    if g.user:
        return redirect(url_for("parent.dashboard") if g.user["role"] == "parent"
                        else url_for("kid.home"))
    if g.account:
        return redirect(account_destination(g.account))
    if g.huawei_setup:
        return redirect(url_for("auth.account_setup"))
    return redirect(url_for("auth.parent_login"))


@bp.get("/who")
def who():
    if not g.account:
        return redirect(url_for("auth.account_setup" if g.huawei_setup else "auth.parent_login"))
    if not profile_ready(g.account):
        return redirect(account_destination(g.account))
    if not g.family_id:
        archives = [] if g.family_unavailable else archived_families(g.account["_id"])
        return render_template("auth/who.html", members=None, archives=archives,
                               invitations_enabled=feature_enabled("family_invites"))
    members = get_db().users.find(visible_members()).sort([("role", -1), ("name", 1)])
    return render_template("auth/who.html", members=members)


@bp.post("/who/restore")
def restore():
    if not profile_ready(g.account) or g.family_unavailable or request.form.get("confirm") != "yes":
        abort(403)
    if g.family_id:
        return "请先解绑当前家庭。", 409
    match = re.fullmatch(r"([0-9a-f]{24}):([0-9]{1,18})", request.form.get("archive", ""))
    if not match:
        abort(400)
    if _rate_limited(registry(), "family-restore", str(g.account["_id"]), limit=5, global_scope=True):
        return "尝试次数过多，请 15 分钟后重试。", 429
    try:
        restore_family(g.account_session, oid(match[1]), int(match[2]),
                       request.form.get("password", ""), request.form.get("pin", ""))
    except ValueError:
        flash("未能恢复家庭。请核对账号密码、原家长 PIN 和家庭归档状态。", "error")
    else:
        flash("家庭已恢复，请重新选择身份。", "success")
    return redirect(url_for("public.who"))


@bp.post("/who/family")
def new_family():
    if not profile_ready(g.account):
        abort(403)
    account_id = g.account["_id"]
    root = registry()
    if g.family_id or g.family_unavailable:
        return "请先解绑当前家庭。", 409
    name = request.form.get("name", "").strip()
    display_name = request.form.get("display_name", "").strip()
    pin = request.form.get("pin", "").strip()
    timezone_name = request.form.get("timezone", current_app.config["TIMEZONE"])
    try:
        ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError):
        abort(400)
    if not 1 <= len(name) <= 80 or not 1 <= len(display_name) <= 40 or not valid_pin(pin):
        abort(400)
    if _rate_limited(root, "create-family", str(account_id), limit=6):
        abort(429)
    if not create_family(account_id, name, timezone_name, display_name, pin):
        return "每个账号只能创建一个家庭。", 409
    return redirect(url_for("public.who"))


@bp.post("/who/join")
def join():
    if not profile_ready(g.account) or g.family_unavailable:
        abort(403)
    if not feature_enabled("family_invites"):
        return "邀请码加入暂时停用。", 503
    code = request.form.get("code", "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{24}", code):
        flash("请填写有效的一次性邀请码。", "error")
        return redirect(url_for("public.who"))
    root = registry()
    if _rate_limited(root, "join-family", str(g.account["_id"]), limit=16):
        abort(429)
    invite = root.family_invitations.find_one({"_id": token_key(code), "status": "open",
                                               "expires_at": {"$gt": now()}})
    if not invite or not root.families.find_one({"_id": invite["family_id"], **OPEN_FAMILY}):
        flash("邀请码无效、已使用或已过期。", "error")
        return redirect(url_for("public.who"))
    target = None
    if "parent_id" in invite:
        target = managed_parent(invite["family_id"], invite["parent_id"])
        if not target or target.get("auth_version", 0) != invite["parent_version"]:
            flash("关联邀请已失效，请重新获取。", "error")
            return redirect(url_for("public.who"))
    if request.form.get("confirm") != "yes":
        if g.family_id:
            return "请先解绑当前家庭。", 409
        settings = family_db(invite["family_id"]).family_settings.find_one({"_id": "family"}) or {}
        return render_template("auth/join.html", code=code, parent_name=target["name"] if target else None,
                               invite_name=settings.get("family_name") or "Questly 家庭")
    display_name = request.form.get("display_name", "").strip()
    pin = request.form.get("pin", "")
    if target and _rate_limited(root, "claim-parent", str(target["_id"]), limit=5, global_scope=True):
        return "尝试次数过多，请 15 分钟后重试。", 429
    try:
        join_family(g.account["_id"], code, display_name, pin, old_pin=request.form.get("old_pin"))
    except ValueError as error:
        flash(str(error), "error")
    return redirect(url_for("public.who"))


@bp.post("/family/leave")
def leave():
    if not g.is_family_parent or request.form.get("confirm") != "yes":
        abort(403)
    try:
        leave_family(g.account["_id"], g.family_id)
    except ValueError as error:
        flash(str(error), "error")
        return redirect(url_for("parent.family", _anchor="family-invitations"))
    return redirect(url_for("public.who"))

@bp.get("/favicon.ico")
def favicon():
    """Browsers ask for this regardless of the <link> tags; answer it so the
    logs stay clean."""
    return send_from_directory(
        os.path.join(current_app.root_path, "static", "icons"),
        "favicon-32.png",
        mimetype="image/png",
    )


@bp.get("/healthz")
def healthz():
    try:
        registry().command("ping")
    except Exception:  # pragma: no cover - never expose database details
        return jsonify(status="degraded"), 503
    return jsonify(status="ok")


@bp.get("/service-worker.js")
def service_worker():
    response = send_from_directory(
        os.path.join(current_app.root_path, "static"), "service-worker.js",
        mimetype="application/javascript",
    )
    response.headers["Cache-Control"] = "no-cache"
    response.headers["Service-Worker-Allowed"] = "/"
    return response
