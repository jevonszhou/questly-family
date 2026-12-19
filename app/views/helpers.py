"""Route guards shared by the blueprints."""

import re
from functools import wraps

from flask import abort, current_app, flash, g, redirect, render_template, request, url_for

from ..models import oid
from ..notify import mark_all_read, mark_read, news_page
from ..services.redemptions import display_redemptions
from .partial import access_redirect, member_scope, preview_layout, render_navigation_page


def _news_targets(db, items, *, detail=False):
    """Resolve only stored references in this family. Never match free text or follow a stored URL."""
    scope = {"kid_id": g.user["_id"]} if g.user["role"] == "kid" else {}
    for key, collection in (("claim_id", db.quest_claims), ("redemption_id", db.redemptions)):
        ids = {oid(n[key]) for n in items if n.get(key)} - {None}
        if not ids:
            continue
        rows = collection.find({"_id": {"$in": list(ids)}, **scope}, None if detail else {"status": 1})
        if detail and key == "redemption_id":
            rows = display_redemptions(db, rows)
        by_id = {row["_id"]: row for row in rows}
        for n in items:
            if n.get(key) and (row := by_id.get(oid(n[key]))):
                n["target"] = row
                n["is_order"] = key == "redemption_id"


def render_news(db, template, localize, **context):
    user_id = g.user["_id"]
    child = request.args.get("kid") if g.user["role"] == "parent" else None
    if request.method == "POST":
        if request.form.get("mark_all") != member_scope():
            abort(400)
        mark_all_read(db, user_id)
        return redirect(url_for(request.endpoint, kid=child))

    newer = "after" in request.args
    anchor = request.args.get("after" if newer else "before")
    cursor = oid(anchor)
    if (newer and "before" in request.args) or (anchor is not None and not cursor):
        abort(400)
    page_args = {"kid": child, "after" if newer else "before": cursor}
    if preview_layout() and "notice" in request.args:
        notice_id = oid(request.args["notice"])
        notice = notice_id and db.notifications.find_one({"_id": notice_id, "user_id": user_id})
        if not notice:
            abort(404)
        _news_targets(db, [notice], detail=True)
        return render_navigation_page(
            template, items=[], focused_notice=notice, news_back=url_for(request.endpoint, **page_args),
            **context,
        )
    batch = news_page(db, user_id, cursor=cursor, newer=newer)
    if batch is None:
        abort(404)
    items, has_newer, has_older = batch
    displayed = [localize(item) for item in items]
    if preview_layout():
        _news_targets(db, displayed)
    purpose = request.headers.get("Sec-Purpose", request.headers.get("Purpose", ""))
    from .partial import flow_marker, navigation_enabled
    native = (preview_layout() and navigation_enabled() and "QuestlyNav/1" in request.user_agent.string.split()
              and harmony_client() and flow_marker())
    if request.method == "GET" and "prefetch" not in purpose.lower() and not native:
        mark_read(db, user_id, items)
    return render_navigation_page(
        template, items=displayed, news_page_args=page_args, news_scope=member_scope(), news_child=child,
        newer=items[0]["_id"] if items and has_newer else None,
        older=items[-1]["_id"] if items and has_older else None, **context,
    )


def harmony_client():
    """Select the embedded client UI. Account and feature checks remain independent."""
    return "QuestlyHarmony" in request.user_agent.string


def harmony_version():
    """Display only. Legacy builds send the client marker without a version."""
    match = re.search(r"\bQuestlyHarmony/([0-9]{1,4}(?:\.[0-9]{1,4}){2})(?:\s|$)", request.user_agent.string)
    return match[1] if match else None


def parent_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not g.user:
            return access_redirect(url_for("public.index"), 401)
        if g.user["role"] != "parent":
            flash("这是家长页面，请使用家长账户登录。", "warn")
            return access_redirect(url_for("kid.home"), 403)
        return view(*args, **kwargs)
    return wrapped


def kid_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not g.user:
            return access_redirect(url_for("public.index"), 401)
        if g.user["role"] != "kid":
            return access_redirect(url_for("parent.dashboard"), 403)
        return view(*args, **kwargs)
    return wrapped


def safe_next(default):
    """Return the form's `next` target, but only if it's a path on this site.
    Stops a crafted form from bouncing a signed-in parent off to another host."""
    from flask import request
    target = request.form.get("next", "")
    if target.startswith("/") and not target.startswith("//"):
        return target
    return default


def local_now():
    from datetime import datetime
    return datetime.now(g.timezone)


def as_int(value, default=0, low=None, high=None):
    try:
        out = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    if low is not None:
        out = max(low, out)
    if high is not None:
        out = min(high, out)
    return out


def check_goal_reached(db, kid_id):
    """If a child has just crossed the price of what they're saving for, tell
    them — once. The flag resets whenever they pick a different goal."""
    from ..models import get_reward, get_user
    from ..notify import notify

    kid = get_user(db, kid_id)
    if not kid or kid.get("role") != "kid" or not kid.get("goal_reward_id"):
        return
    if kid.get("goal_notified"):
        return

    reward = get_reward(db, kid["goal_reward_id"])
    if not reward or kid.get("points", 0) < reward["cost"]:
        return

    db.users.update_one({"_id": kid["_id"]}, {"$set": {"goal_notified": True}})
    notify(db, kid, "goal_reached",
           f"You can get {reward['title']}!",
           f"You've saved up {reward['cost']} points. It's waiting in the shop.")


def appearance():
    """Share the browser palette across modes, including signed-out pages."""
    from ..db import get_db
    from ..models import THEMES, set_member_theme

    if request.method == "GET":
        return render_template("kid/theme.html", kid=g.user, themes=THEMES)
    key = request.form.get("theme", "")
    response = redirect(url_for(request.blueprint + ".theme"))
    if set_member_theme(get_db(), g.user, key):
        response.set_cookie("questly_theme", key, max_age=365 * 24 * 60 * 60,
                            httponly=True, samesite="Lax", secure=current_app.config["SESSION_COOKIE_SECURE"])
        flash("外观已更新。", "success")
    else:
        flash("请选择有效的主题。", "error")
    return response
