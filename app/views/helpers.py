"""Route guards shared by the blueprints."""

import re
from functools import wraps

from flask import current_app, flash, g, redirect, render_template, request, url_for

from .partial import access_redirect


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
