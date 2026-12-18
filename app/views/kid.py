import re

from flask import (Blueprint, flash, g, redirect, render_template, request,
                   session, url_for)

from ..db import get_db
from ..i18n import translate
from ..models import (annotate_rewards, claim_quest, clear_kid_goal, get_quest, restore_kid_goal,
                      period_key, toggle_subtask,
                      get_reward, goal_for, history_for, list_rewards,
                      quests_for_kid, redeem, redemptions_for, set_kid_goal)
from ..models import get_user, list_parents
from ..notify import compose, notify_many
from ..services.pets import active_pet, customize_pet, pet_history, pet_overview
from ..services.points import EARNED_KINDS
from .helpers import appearance, kid_required, local_now, render_news, safe_next
from .partial import form_result, form_unavailable, preview_layout, render_navigation_page, vary_navigation
from .preview import dashboard_preview, period_response, records_preview

bp = Blueprint("kid", __name__, url_prefix="/me")
bp.after_request(vary_navigation)


def _home_tasks(quests, claims):
    """Keep the latest submission in place while leaving room for actionable tasks."""
    latest = claims[0].get("quest_id") if claims and claims[0]["status"] == "pending" else None

    def priority(task):
        if task["state"] == "open" or (task["_id"] == latest and task["state"] == "pending"):
            return int(bool(task["steps_left"]))
        return 2 if task["state"] == "pending" else 3

    return sorted(quests, key=priority)[:3]


@bp.get("/")
@kid_required
def home():
    db = get_db()
    kid = g.user
    now = local_now()
    if response := period_response(db, kid, now):
        return response
    quests = quests_for_kid(db, kid, now)
    rewards = annotate_rewards(db, list_rewards(db), kid, now)

    goal, chosen = goal_for(db, kid, rewards)
    balance = kid.get("points", 0)
    earnings = list(db.transactions.find({
        "kid_id": kid["_id"], "kind": {"$in": EARNED_KINDS}, "delta": {"$gt": 0},
    }).sort("created_at", -1).limit(8))
    if preview_layout():
        scope = {"kid_id": kid["_id"]}
        claims = list(db.quest_claims.find(scope).sort("created_at", -1).limit(3))
        orders = redemptions_for(db, kid["_id"], limit=3)
        claim_count, order_count = len(claims), len(orders)
        # Only mixed histories display totals. A full preview may be truncated.
        if claims and orders:
            if claim_count == 3:
                claim_count = db.quest_claims.count_documents(scope)
            if order_count == 3:
                order_count = db.redemptions.count_documents(scope)
        return render_navigation_page(
            "preview/home.html", **dashboard_preview(db, kid, now, quests=_home_tasks(quests, claims), rewards=rewards),
            goal=goal, goal_chosen=chosen, goal_reached=bool(goal and balance >= goal["cost"]),
            claims=claims, redemptions=orders, claim_count=claim_count, order_count=order_count,
            history=earnings,
        )

    return render_navigation_page(
        "kid/home.html",
        kid=kid,
        quests=quests,
        open_quests=[q for q in quests if q["state"] == "open"],
        goal=goal,
        goal_chosen=chosen,
        goal_reached=bool(goal and balance >= goal["cost"]),
        affordable=[r for r in rewards if r["cost"] <= balance and not r["sold_out"]],
        history=earnings,
        pet=active_pet(db, kid["_id"]),
    )


@bp.get("/tasks")
@kid_required
def tasks():
    return render_navigation_page(
        "kid/tasks.html", kid=g.user, quests=quests_for_kid(get_db(), g.user, local_now()),
    )


@bp.get("/shop")
@kid_required
def shop():
    db = get_db()
    redemptions = redemptions_for(db, g.user["_id"], limit=20)
    return render_navigation_page(
        "kid/shop.html",
        kid=g.user,
        rewards=annotate_rewards(db, list_rewards(db), g.user, local_now()),
        goal_id=g.user.get("goal_reward_id"),
        pending=[r for r in redemptions if r["status"] == "pending"],
        preview_redemptions=redemptions,
    )


@bp.post("/shop/<reward_id>/buy")
@kid_required
def buy(reward_id):
    destination = url_for("kid.home" if request.form.get("from_home") == "1" else "kid.shop")
    if unavailable := form_unavailable(destination):
        return unavailable
    db = get_db()
    reward = get_reward(db, reward_id)
    if not reward:
        flash("该奖励当前不可兑换。", "error")
        return form_result(destination, accepted=False)

    redemption, error = redeem(
        db, g.user, reward, local_now(), request.form.get("idempotency_key"),
        quoted_cost=request.form.get("quoted_cost"),
    )
    if error:
        flash(error, "error")
    elif not redemption.get("replayed"):
        notify_redemption_waiting(db, g.user, reward, redemption)
        session["celebrate"] = f"你兑换了 {reward['title']}！请让家长交付给你。"
    return form_result(destination, accepted=not error)


def notify_redemption_waiting(db, child, reward, redemption):
    left = (get_user(db, child["_id"]) or {}).get("points", 0)
    title = f"{child['name']} 兑换了 {redemption['reward_title']}"
    if redemption.get("requested_by_id", child["_id"]) != child["_id"]:
        title = f"{redemption['requested_by']} 为 {title}"
    notify_many(
        db, list_parents(db), "approval_waiting",
        f"{redemption.get('reward_emoji', '')} {title}".strip(),
        compose(
            f"花费：{redemption['cost']} 积分",
            f"{child['name']} 还剩 {left} 积分",
            reward.get("description"),
            "请交付奖励，然后在 Questly 中标记为已交付。",
        ),
        redemption_id=redemption["_id"],
    )


def notify_claim_waiting(db, child, quest, claim, *, parent=None):
    submitter = f"{parent['name']} 代 {child['name']}" if parent else child["name"]
    notify_many(
        db, list_parents(db), "approval_waiting",
        f"{quest.get('emoji', '')} {submitter} 提交了{quest['title']}".strip(),
        compose(f"任务奖励：{quest['points']} 积分", "请在 Questly 中审核任务申请。"),
        claim_id=claim["_id"],
    )


def _quest_destination():
    return url_for("kid.tasks" if request.form.get("return_to") == "tasks" else "kid.home")


@bp.post("/quests/<quest_id>/done")
@kid_required
def finish_quest(quest_id):
    destination = _quest_destination()
    if unavailable := form_unavailable(destination):
        return unavailable
    db = get_db()
    quest = get_quest(db, quest_id)
    if not quest or not quest.get("active"):
        flash("该任务已下架。", "error")
        return form_result(destination, accepted=False)

    assigned = quest.get("assigned_to") or []
    if assigned and g.user["_id"] not in assigned:
        flash("该任务未分配给你。", "error")
        return form_result(destination, accepted=False)

    claim, error = claim_quest(
        db, quest, g.user, local_now(), request.form.get("idempotency_key"),
        submit_note=request.form.get("submit_note", ""),
    )
    if error:
        flash(error, "warn")
    else:
        # Only the receipt goes into the session, never the note itself.
        session["submitted_draft"] = f'{quest["_id"]}:{claim["period"]}'
        if not claim.get("replayed"):
            notify_claim_waiting(db, g.user, quest, claim)
            session["celebrate"] = translate("已提交申请，家长通过后将获得 {0} 积分。").format(claim["points"])
    return form_result(destination, accepted=not error)


@bp.post("/goal/<reward_id>")
@kid_required
def set_goal(reward_id):
    """Save up for a particular reward. Posting 'clear' goes back to automatic."""
    destination = safe_next(url_for("kid.shop"))
    if unavailable := form_unavailable(destination):
        return unavailable
    db = get_db()
    if reward_id == "undo":
        error = restore_kid_goal(db, g.user, request.form.get("token"))
        flash(translate(error or "已恢复存分目标。"), "warn" if error else "success")
        return form_result(destination, accepted=not error)
    if reward_id == "clear":
        current = g.user.get("goal_reward_id")
        reward = get_reward(db, current)
        token = clear_kid_goal(db, g.user, request.form.get("goal_id", current))
        if not token:
            flash(translate("目标已变更或撤销已过期。"), "warn")
            return form_result(destination, accepted=False)
        title = reward["title"] if reward else translate("奖励")
        flash({"text": translate("已取消为「{0}」存分。").format(title), "token": token}, "goal-cleared")
        return form_result(destination, accepted=True)

    reward = get_reward(db, reward_id)
    if not reward or not reward.get("active"):
        flash("该奖励当前不可兑换。", "error")
    else:
        set_kid_goal(db, g.user["_id"], reward["_id"])
        flash(f"已设定存积分目标：{reward['emoji']} {reward['title']}。", "success")
    return form_result(destination, accepted=bool(reward and reward.get("active")))


@bp.get("/theme")
@kid_required
def theme():
    return appearance()


@bp.post("/theme")
@kid_required
def choose_theme():
    return appearance()


@bp.post("/quests/<quest_id>/step/<subtask_id>")
@kid_required
def tick_step(quest_id, subtask_id):
    destination = _quest_destination()
    if unavailable := form_unavailable(destination):
        return unavailable
    db = get_db()
    quest = get_quest(db, quest_id)
    if not quest or not quest.get("active"):
        flash("该任务已下架。", "error")
        return form_result(destination, accepted=False)

    assigned = quest.get("assigned_to") or []
    if assigned and g.user["_id"] not in assigned:
        flash("该任务未分配给你。", "error")
        return form_result(destination, accepted=False)

    complete = request.form.get("complete")
    if complete not in (None, "0", "1"):
        flash("步骤状态无效，请刷新后重试。", "error")
        return form_result(destination, accepted=False)
    if not any(step["id"] == subtask_id for step in quest.get("subtasks") or []):
        flash("该步骤已更新，请刷新后重试。", "error")
        return form_result(destination, accepted=False)

    key = period_key(quest.get("repeat", "daily"), local_now())
    toggle_subtask(db, quest, g.user, key, subtask_id,
                   completed=None if complete is None else complete == "1")
    return form_result(f"{destination}#quest-{quest['_id']}", accepted=True)


def _news_copy(item):
    """Localize stock and goal notices on read, preserving custom descriptions and stored history."""
    title, body = item.get("title", ""), item.get("body") or ""
    if item.get("event") == "shop_new":
        prefix, sep, reward = title.partition("New in the shop: ")
        if sep and len(prefix.strip()) <= 4:
            title = translate("奖励上新：{0}").format(reward)
            lines = body.split("\n")
            if cost := re.fullmatch(r"Costs (\d+) points", lines[0]):
                lines[0] = translate("兑换需要 {0} 积分").format(cost[1])
            if lines[-1].startswith("Available: "):
                lines[-1] = translate("可兑换数量：{0}").format(lines[-1].removeprefix("Available: "))
            body = "\n".join(lines)
    elif item.get("event") == "goal_reached" and title.startswith("You can get ") and title.endswith("!"):
        title = translate("已达成目标：{0}").format(title.removeprefix("You can get ")[:-1])
        if cost := re.fullmatch(r"You've saved up (\d+) points\. It's waiting in the shop\.", body):
            body = translate("已攒够 {0} 积分，可以去兑换奖励了。").format(cost[1])
    return {**item, "title": title, "body": body}


@bp.route("/news", methods=["GET", "POST"])
@kid_required
def news():
    return render_news(get_db(), "kid/news.html", _news_copy, kid=g.user)


@bp.get("/stuff")
@kid_required
def stuff():
    db = get_db()
    preview = preview_layout()
    history_view = preview and request.args.get("tab") == "history"
    local = local_now()
    if not history_view and (response := period_response(db, g.user, local, wallet=True)):
        return response
    return render_navigation_page(
        "kid/stuff.html",
        **records_preview(db, g.user, local),
        kid=g.user,
        history=[] if history_view else history_for(db, g.user["_id"], limit=100),
        redemptions=[] if preview else redemptions_for(db, g.user["_id"], limit=50),
        classic_claims=[] if preview else list(
            db.quest_claims.find({"kid_id": g.user["_id"]}).sort([("created_at", -1), ("_id", -1)]).limit(20)
        ),
    )


@bp.get("/pet")
@kid_required
def pet():
    db = get_db()
    companion, rules = pet_overview(db, g.user["_id"])
    return render_navigation_page("kid/pet.html", kid=g.user, pet=companion, pet_rules=rules,
                                  history=pet_history(db, g.user["_id"], limit=50))


@bp.post("/pet/customize")
@kid_required
def customize_companion():
    destination = url_for("kid.pet")
    if unavailable := form_unavailable(destination):
        return unavailable
    ok = customize_pet(get_db(), g.user, request.form.get("name", ""),
                       request.form.get("species", "cat"))
    flash("宠物资料已更新。" if ok else "还没有可修改的宠物。",
          "success" if ok else "error")
    return form_result(destination, accepted=ok)
