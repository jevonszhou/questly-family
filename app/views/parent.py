from flask import (Blueprint, abort, flash, g, redirect, render_template,
                   request, url_for, current_app)
from functools import lru_cache
from hmac import compare_digest
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones
from re import fullmatch
from unicodedata import category

from pymongo.errors import DuplicateKeyError
from werkzeug.security import generate_password_hash
from ..i18n import LANGUAGES, translate

from ..db import get_db, registry
from ..families import end_account, invitation_hours, issue_invitation, needs_account_setup, pin_fields, valid_pin
from ..models import (AVATARS, COLORS, PARENT_AVATARS, REPEAT_CHOICES,
                      STOCK_PERIODS, STOCK_SCOPES, check_password,
                      claim_quest, parse_subtasks,
                      create_kid, decide_quest_claim,
                      decide_redemption, get_quest, get_reward, get_user,
                      history_for, list_kids, list_parents, list_quests,
                      annotate_rewards, list_rewards, now, oid, pending_claims, pending_redemptions,
                      quests_for_children, recent_activity, redemptions_for, set_kid_pin, stock_label, stock_mode,
                      verify_member_pin)
from ..notify import compose, notify, notify_many
from .helpers import appearance, as_int, check_goal_reached, local_now, parent_required, render_news, safe_next
from .partial import (form_result, form_unavailable, member_scope,
                      preview_layout, render_navigation_page, vary_navigation)
from .preview import all_children_selected, dashboard_preview, period_response, records_preview, selected_child
from ..services.points import PointsRequestConflict, PointsRuleError, adjust_manual_points, manual_rules
from ..services.quests import QuestNoteTooLong
from ..services.redemptions import RefundUnavailable, display_redemptions, redeem
from .kid import notify_claim_waiting, notify_redemption_waiting
from .auth import _rate_limited, account_contacts, password_matches
from .identities import identity_context, may_update_identity, update_identity
from ..version import HARMONY_RELEASES, RELEASE_NOTES, VERSION_LABEL
from ..services.pets import (PET_POINT_KINDS, active_pet, adjust_pet_hp,
                             adopt_pet, pet_history, pet_overview, pet_rules_for,
                             update_pet_rules)

bp = Blueprint("parent", __name__, url_prefix="/parent")
bp.after_request(vary_navigation)

QUICK_AWARDS = [10, 25, 50, 100]


def _manual_context(db):
    rules = manual_rules(db)
    return {
        "manual_scope": member_scope(), "manual_rules": rules,
        "quick": [amount for amount in QUICK_AWARDS if amount <= rules["max_manual_delta"]],
    }


@bp.get("/")
@parent_required
def dashboard():
    db = get_db()
    if preview_layout():
        child = selected_child()
        local = local_now()
        if response := period_response(db, child, local):
            return response
        data = dashboard_preview(db, child, local) if child else {}
        return render_navigation_page(
            "preview/home.html", **data, **_manual_context(db),
            claims=pending_claims(db, kid_id=child["_id"]) if child else [],
            redemptions=pending_redemptions(db, kid_id=child["_id"]) if child else [],
        )
    return render_navigation_page(
        "parent/dashboard.html", kids=list_kids(db),
        **_manual_context(db), activity=recent_activity(db, limit=12),
        redemptions=pending_redemptions(db), claims=pending_claims(db),
    )


# ---------------------------------------------------------------------------
# points
# ---------------------------------------------------------------------------

@bp.post("/award")
@parent_required
def award():
    destination = safe_next(url_for("parent.dashboard"))
    if unavailable := form_unavailable(destination):
        return unavailable
    if not compare_digest(request.form.get("member_scope", "").encode(), member_scope().encode()):
        flash("当前家庭或身份已变化，请刷新页面后重试。", "warn")
        return form_result(destination, accepted=False)
    db = get_db()
    kid_id = request.form.get("kid_id", "")
    raw_amount = request.form.get("amount", "").strip()
    amount = int(raw_amount) if fullmatch(r"[0-9]{1,10}", raw_amount) else 0
    if request.form.get("negate"):
        amount = -amount
    reason = request.form.get("reason", "").strip()
    key = request.form.get("idempotency_key", "")
    if not fullmatch(r"[0-9a-f]{32}", key):
        flash("积分表单已过期，请刷新页面后重试。", "warn")
        return form_result(destination, accepted=False)
    try:
        kid, entry = adjust_manual_points(
            db, kid_id, amount, reason, g.user, idempotency_key=key,
        )
    except PointsRuleError as error:
        flash({"token": key, "text": str(error)}, "points-rejected")
        return form_result(destination, accepted=False)
    except PointsRequestConflict as error:
        flash(str(error), "warn")
        return form_result(destination, accepted=False)
    if not kid:
        target = get_user(db, kid_id)
        if target and target.get("role") == "kid" and target.get("status") == "inactive":
            flash("此儿童账号已停用。", "error")
        elif amount < 0 and target and target.get("role") == "kid":
            message = translate("积分不足。当前余额为 {0}，不能扣除 {1}。").format(target.get("points", 0), abs(amount))
            flash({"token": key, "text": message}, "points-rejected")
        else:
            flash("找不到这个孩子。", "error")
    else:
        if amount > 0 and not entry.get("replayed"):
            check_goal_reached(db, kid["_id"])
        message = "已为{0}加 {1} 分，当前余额 {2} 分。" if amount > 0 else "已为{0}扣 {1} 分，当前余额 {2} 分。"
        flash(translate(message).format(kid["name"], abs(amount), kid["points"]), "success")
    return form_result(destination, accepted=bool(kid))


@bp.get("/kid/<kid_id>")
@parent_required
def kid_detail(kid_id):
    db = get_db()
    kid = get_user(db, kid_id)
    if not kid or kid["role"] != "kid" or kid.get("status") == "inactive":
        flash("Couldn't find that child.", "error")
        return redirect(url_for("parent.dashboard"))
    preview = preview_layout()
    history_view = preview and request.args.get("tab") == "history"
    local = local_now()
    if not history_view and (response := period_response(db, kid, local, wallet=True)):
        return response
    data = records_preview(db, kid, local)
    return render_navigation_page(
        "parent/kid_detail.html",
        **data,
        kid=kid,
        **_manual_context(db),
        history=[] if history_view else history_for(db, kid["_id"], limit=60),
        redemptions=[] if preview else redemptions_for(db, kid["_id"], limit=20),
        avatars=AVATARS,
        pet=active_pet(db, kid["_id"]),
    )


@bp.route("/kid/<kid_id>/pet", methods=["GET", "POST"])
@parent_required
def kid_pet(kid_id):
    db = get_db()
    kid = get_user(db, kid_id)
    if not kid or kid.get("role") != "kid" or kid.get("status") == "inactive":
        flash("找不到这个孩子。", "error")
        return redirect(url_for("parent.family"))
    if request.method == "POST":
        destination = url_for("parent.kid_pet", kid_id=kid_id)
        if unavailable := form_unavailable(destination):
            return unavailable
        action = request.form.get("action")
        if action == "adjust":
            try:
                delta = int(request.form.get("delta", "0"))
            except (TypeError, ValueError):
                delta = 0
            event, error = adjust_pet_hp(db, kid, delta,
                                         request.form.get("reason", ""), g.user)
            flash(error or f"宠物生命值已调整为 {event['hp_after']}。",
                  "error" if error else "success")
        elif action == "adopt":
            pet, error = adopt_pet(db, kid, request.form.get("name", ""),
                                   request.form.get("species", "cat"), g.user)
            flash(error or f"已为 {kid['name']} 设置新的宠物。",
                  "error" if error else "success")
        else:
            abort(400)
        return form_result(destination, accepted=not error)
    companion, rules = pet_overview(db, kid["_id"])
    history = list(db.pet_events.find({"kid_id": kid["_id"]})
                   .sort("created_at", -1).limit(100))
    pets = list(db.pets.find({"kid_id": kid["_id"]}).sort("created_at", -1))
    return render_navigation_page(
        "parent/pet.html", kid=kid, pet=companion,
        history=history, pets=pets, pet_rules=rules, **_manual_context(db),
        preview_chart={"period": 7},
    )


@bp.route("/pet-rules", methods=["GET", "POST"])
@parent_required
def pet_rules():
    db = get_db()
    rules = pet_rules_for(db)
    if request.method == "POST":
        try:
            maximum = int(request.form.get("max_hp", "100"))
            numerator = int(request.form.get("ratio_numerator", "1"))
            denominator = int(request.form.get("ratio_denominator", "1"))
        except (TypeError, ValueError):
            maximum, numerator, denominator = 0, 0, 0
        thresholds = hp_thresholds(maximum)
        updated_rules = {
            "enabled": bool(request.form.get("enabled")),
            "max_hp": maximum, "ratio_numerator": numerator,
            "ratio_denominator": denominator,
            "apply_kinds": [kind for kind in PET_POINT_KINDS if kind in request.form.getlist("apply_kinds")],
            "thresholds": thresholds,
        }
        ok, error = update_pet_rules(db, g.user, updated_rules,
                                     request.form.get("reason", ""))
        flash(error or "宠物规则已保存。", "error" if error else "success")
        return redirect(url_for("parent.pet_rules", kid=oid(request.args.get("kid"))))
    return render_template("parent/pet_rules.html", rules=rules, rules_child=selected_child(),
                           point_kinds=PET_POINT_KINDS)


def hp_thresholds(maximum):
    if maximum > 0:
        import math
        care = max(1, math.ceil(maximum * .2))
        good = max(care, math.ceil(maximum * .5))
        healthy = max(good, math.ceil(maximum * .8))
        ranges = [(1, care - 1, "weak", "虚弱"),
                  (care, good - 1, "care", "需要照顾"),
                  (good, healthy - 1, "good", "良好"),
                  (healthy, maximum, "healthy", "健康")]
        thresholds = [{"min": 0, "max": 0, "status": "recover", "label_zh": "需要恢复"}]
        thresholds.extend({"min": low, "max": high, "status": state, "label_zh": label}
                          for low, high, state, label in ranges if low <= high)
    else:
        thresholds = []
    return thresholds


@lru_cache(maxsize=1)
def _timezone_options():
    return tuple(sorted(available_timezones()))


@bp.route("/settings", methods=["GET", "POST"])
@parent_required
def settings():
    db = get_db()
    doc = db.family_settings.find_one({"_id": "family"}) or {}
    if request.method == "POST":
        name = request.form.get("family_name", "").strip()[:80]
        locale = request.form.get("default_locale", "zh_CN")
        timezone_name = request.form.get("timezone", "Asia/Shanghai")
        error = None
        try:
            if timezone_name not in _timezone_options():
                raise ValueError
            ZoneInfo(timezone_name)
        except (ZoneInfoNotFoundError, ValueError):
            error = "时区无效。"
        if locale not in LANGUAGES:
            error = "语言无效。"
        if not name:
            error = "请填写家庭名称。"
        if error:
            flash(error, "error")
        else:
            before = {k: doc.get(k) for k in ("family_name", "default_locale", "timezone")}
            after = {"family_name": name, "default_locale": locale,
                     "timezone": timezone_name}
            db.family_settings.update_one(
                {"_id": "family"},
                {"$set": {**after, "updated_at": __import__("datetime").datetime.now(
                    __import__("datetime").timezone.utc), "updated_by": g.user["_id"]}},
                upsert=True)
            db.audit_logs.insert_one({
                "actor_id": g.user["_id"], "actor_role": "parent",
                "action": "family_settings.updated", "target_type": "family_settings",
                "target_id": "family", "before": before, "after": after,
                "reason": "家长更新家庭设置", "created_at": __import__("datetime").datetime.now(
                    __import__("datetime").timezone.utc),
            })
            g.timezone = ZoneInfo(timezone_name)
            flash("家庭设置已保存。", "success")
        return redirect(url_for("parent.settings"))
    doc.setdefault("family_name", "我们的家")
    doc.setdefault("default_locale", "zh_CN")
    doc.setdefault("timezone", "Asia/Shanghai")
    from .releases import family_releases
    return render_navigation_page(
        "parent/settings.html", settings=doc, timezones=_timezone_options(), app_version=VERSION_LABEL,
        center=family_releases(), releases=RELEASE_NOTES,
        harmony_releases=HARMONY_RELEASES,
    )


# ---------------------------------------------------------------------------
# approvals
# ---------------------------------------------------------------------------

@bp.get("/approvals")
@parent_required
def approvals():
    db = get_db()
    kid_id = None
    data = {}
    if preview_layout():
        child = selected_child()
        show_all = not child or all_children_selected()
        finished = {"status": {"$in": ["approved", "rejected"]}}
        if not show_all:
            kid_id = child["_id"]
            finished["kid_id"] = kid_id
        recent = list(db.quest_claims.find(finished).sort("decided_at", -1).limit(3))
        rewards = display_redemptions(db, db.redemptions.find(finished).sort("decided_at", -1).limit(3))
        data = {
            "recent_reviews": sorted(
                [(item, False) for item in recent] + [(item, True) for item in rewards],
                key=lambda pair: pair[0].get("decided_at") or pair[0]["created_at"], reverse=True,
            ),
        }
    return render_navigation_page("parent/approvals.html", redemptions=pending_redemptions(db, kid_id=kid_id),
                                  claims=pending_claims(db, kid_id=kid_id), **data)


@bp.post("/approvals/redemption/<redemption_id>")
@parent_required
def decide_redemption_route(redemption_id):
    destination = safe_next(url_for("parent.approvals"))
    if unavailable := form_unavailable(destination):
        return unavailable
    decision = request.form.get("decision")
    if decision not in ("approve", "reject"):
        flash("请选择要执行的审批操作。", "error")
        return form_result(destination, accepted=False)
    approve = decision == "approve"
    # Older pages have no quote. New ones must confirm the amount shown in the dialog.
    quote = request.form.get("quoted_refund")
    if not approve and quote is not None and not fullmatch(r"[1-9][0-9]{0,9}", quote):
        flash("退款金额无效，未执行退款。请刷新后重新确认。", "error")
        return form_result(destination, accepted=False)
    try:
        red = decide_redemption(get_db(), redemption_id, approve, g.user,
                                quoted_refund=int(quote) if not approve and quote is not None else None)
    except RefundUnavailable as error:
        flash(str(error), "error")
        return form_result(destination, accepted=False)
    if not red:
        flash("此申请已处理。", "warn")
    elif approve:
        flash(f"已将「{red['reward_title']}」交付给 {red['kid_name']}。", "success")
    else:
        db = get_db()
        check_goal_reached(db, red["kid_id"])
        flash(f"已拒绝「{red['reward_title']}」，已向{red['kid_name']}退还 {red['refund_amount']} 积分。", "success")
    return form_result(destination, accepted=bool(red))


@bp.post("/approvals/quest/<claim_id>")
@parent_required
def decide_claim_route(claim_id):
    destination = safe_next(url_for("parent.approvals"))
    if unavailable := form_unavailable(destination):
        return unavailable
    decision = request.form.get("decision")
    if decision not in ("approve", "reject"):
        flash("请选择要执行的审批操作。", "error")
        return form_result(destination, accepted=False)
    approve = decision == "approve"
    try:
        claim = decide_quest_claim(
            get_db(), claim_id, approve, g.user, review_note=request.form.get("review_note", ""),
        )
    except QuestNoteTooLong as error:
        flash(str(error), "error")
        return form_result(destination, accepted=False)
    if not claim:
        flash("此申请已处理。", "warn")
    elif approve:
        db = get_db()
        check_goal_reached(db, claim["kid_id"])
        flash(f"{claim['kid_name']} 完成「{claim['quest_title']}」，获得 {claim['points']} 积分。", "success")
    else:
        flash(f"已将「{claim['quest_title']}」退回给 {claim['kid_name']}。", "info")
    return form_result(destination, accepted=bool(claim))


# ---------------------------------------------------------------------------
# rewards
# ---------------------------------------------------------------------------

def _stock_fields(form, existing=None):
    """Read the stock controls off the reward form into storable fields."""
    mode = form.get("stock_mode")
    if mode not in ("unlimited", "fixed", "periodic"):
        # No explicit mode: infer from whether a plain stock number was sent,
        # so a form without the newer controls still behaves as it used to.
        mode = "fixed" if form.get("stock", "").strip() else "unlimited"

    fields = {"stock_mode": mode, "stock": None,
              "stock_limit": None, "stock_period": None, "stock_scope": None}

    if mode == "fixed":
        default = (existing or {}).get("stock") or 0
        fields["stock"] = as_int(form.get("stock"), default=default, low=0, high=9999)
    elif mode == "periodic":
        fields["stock_limit"] = as_int(form.get("stock_limit"), default=1, low=1, high=999)
        period = form.get("stock_period", "daily")
        fields["stock_period"] = period if period in STOCK_PERIODS else "daily"
        scope = form.get("stock_scope", "child")
        fields["stock_scope"] = scope if scope in STOCK_SCOPES else "child"
    return fields


def _stock_identity(reward):
    mode = stock_mode(reward)
    if mode == "fixed":
        return mode, int(reward.get("stock") or 0)
    if mode == "periodic":
        return mode, reward.get("stock_period") or "daily", reward.get("stock_scope") or "child"
    return (mode,)


@bp.get("/rewards")
@parent_required
def rewards():
    db = get_db()
    rewards = [dict(r, stock_text=stock_label(r), mode=stock_mode(r))
               for r in list_rewards(db, active_only=False)]
    child = selected_child() if preview_layout() else None
    if child:
        rewards = annotate_rewards(db, rewards, child, local_now())
    return render_navigation_page("parent/rewards.html", rewards=rewards,
                           redemption_scope=member_scope() if child else "",
                           periods=STOCK_PERIODS, scopes=STOCK_SCOPES,
                           preview_redemptions=redemptions_for(db, child["_id"]) if child else [])


@bp.post("/kid/<kid_id>/rewards/<reward_id>/redeem")
@parent_required
def redeem_reward(kid_id, reward_id):
    page = "parent.dashboard" if request.form.get("from_home") == "1" else "parent.rewards"
    destination = url_for(page, kid=kid_id)
    if unavailable := form_unavailable(destination):
        return unavailable
    key = request.form.get("idempotency_key", "")
    quote = request.form.get("quoted_cost", "")
    if (not compare_digest(request.form.get("member_scope", "").encode(), member_scope().encode())
            or not fullmatch(r"[0-9a-f]{32}", key) or not fullmatch(r"[1-9][0-9]{0,8}", quote)):
        flash("兑换表单已过期，请刷新后重试。", "warn")
        return form_result(destination, accepted=False)

    db = get_db()
    # Never fall back to the first child when a stale form names a missing member.
    child = get_user(db, kid_id)
    reward = get_reward(db, reward_id)
    if not child or child.get("role") != "kid" or child.get("status") == "inactive":
        flash("找不到这个孩子。", "error")
        return form_result(url_for(page), accepted=False)
    if not reward:
        flash("该奖励当前不可兑换。", "error")
        return form_result(destination, accepted=False)

    order, error = redeem(db, child, reward, local_now(), key, quoted_cost=quote, actor=g.user)
    if error:
        flash(error, "error")
    elif not order.get("replayed"):
        notify_redemption_waiting(db, child, reward, order)
        flash("兑换成功，请在兑换记录中确认交付。", "success")
    return form_result(destination, accepted=not error)


@bp.post("/rewards")
@parent_required
def create_reward():
    destination = safe_next(url_for("parent.rewards"))
    if unavailable := form_unavailable(destination):
        return unavailable
    db = get_db()
    title = request.form.get("title", "").strip()[:80]
    if not title:
        flash("请填写奖励名称。", "error")
        return form_result(destination, accepted=False)

    doc = {
        "title": title,
        "description": request.form.get("description", "").strip()[:240],
        "emoji": (request.form.get("emoji", "").strip() or "\U0001f381")[:4],
        "cost": as_int(request.form.get("cost"), default=10, low=1, high=100000),
        "active": True,
    }
    doc.update(_stock_fields(request.form), stock_generation=1, stock_revision=0)
    db.rewards.insert_one(doc)
    notify_many(db, list_kids(db), "shop_new",
                f"{doc['emoji']} New in the shop: {title}",
                compose(f"Costs {doc['cost']} points",
                        doc.get("description"),
                        stock_label(doc) and f"Available: {stock_label(doc)}"))
    flash(f"已将「{title}」添加到奖励商城。", "success")
    return form_result(destination, accepted=True)


@bp.post("/rewards/<reward_id>")
@parent_required
def update_reward(reward_id):
    destination = safe_next(url_for("parent.rewards"))
    if unavailable := form_unavailable(destination):
        return unavailable
    db = get_db()
    reward = get_reward(db, reward_id)
    if not reward:
        flash("Couldn't find that reward.", "error")
        return form_result(destination, accepted=False)

    action = request.form.get("action")
    revision = reward.get("stock_revision")
    submitted = request.form.get("stock_revision")
    if (action == "toggle" or submitted is not None) and submitted != str(revision or 0):
        flash("库存或奖励资料已更新，请刷新后再编辑。", "warn")
        return form_result(destination, accepted=False)
    if action == "toggle":
        active = not reward.get("active", True)
        result = db.rewards.update_one(
            {"_id": reward["_id"], "stock_revision": revision},
            {"$set": {"active": active}, "$inc": {"stock_revision": 1}},
        )
        if not result.matched_count:
            flash("库存或奖励资料已更新，请刷新后再编辑。", "warn")
            return form_result(destination, accepted=False)
        message = translate("已上架「{0}」。" if active else "已下架「{0}」。").format(reward["title"])
        if preview_layout() and not request.form.get("undo"):
            # Only the form for this exact reward revision may reverse the change.
            flash({"text": message, "undo_form": f"reward-toggle-{reward['_id']}-{(revision or 0) + 1}"},
                  "reward-visibility")
        else:
            flash(message, "info")
    elif action == "delete":
        db.rewards.delete_one({"_id": reward["_id"]})
        # Don't leave anyone saving up for something that no longer exists.
        db.users.update_many({"goal_reward_id": reward["_id"]},
                             {"$set": {"goal_reward_id": None}})
        flash(f"Removed '{reward['title']}'.", "info")
    else:
        changes = {
            "title": request.form.get("title", reward["title"]).strip()[:80] or reward["title"],
            "description": request.form.get("description", "").strip()[:240],
            "emoji": (request.form.get("emoji", "").strip() or "\U0001f381")[:4],
            "cost": as_int(request.form.get("cost"), default=reward["cost"], low=1, high=100000),
        }
        changes.update(_stock_fields(request.form, reward))
        generation = reward.get("stock_generation", 0)
        changes["stock_generation"] = generation + (_stock_identity(reward) != _stock_identity(changes))
        result = db.rewards.update_one(
            {"_id": reward["_id"], "stock_revision": revision},
            {"$set": changes, "$inc": {"stock_revision": 1}},
        )
        if result.matched_count:
            flash(f"已更新「{reward['title']}」。", "success")
        else:
            flash("库存或奖励资料已更新，请刷新后再编辑。", "warn")
            return form_result(destination, accepted=False)
    return form_result(destination, accepted=True)


# ---------------------------------------------------------------------------
# quests
# ---------------------------------------------------------------------------

def _current_tasks(kids, quests, progress, show_all):
    """Keep quest order and group a family-wide quest into one choice of recipient."""
    by_quest = {}
    for kid in kids:
        for task in progress[kid["_id"]]:
            by_quest.setdefault(task["_id"], []).append((kid, task))
    assigned, shared = [], []
    for quest in quests:
        targets = by_quest.get(quest["_id"], [])
        if show_all and not quest.get("assigned_to") and targets:
            shared.append(targets)
        else:
            assigned.extend([target] for target in targets)
    return assigned, shared


@bp.get("/quests")
@parent_required
def quests():
    db = get_db()
    quests = list_quests(db, active_only=False)
    assigned, shared = [], []
    if preview_layout():
        child = selected_child()
        kids = g.preview_children
        selected = kids
        if child and not all_children_selected():
            selected = [child]
            quests = [q for q in quests if not q.get("assigned_to") or child["_id"] in q["assigned_to"]]
        progress = quests_for_children(db, selected, quests, local_now())
        assigned, shared = _current_tasks(selected, quests, progress, all_children_selected())
    else:
        kids = list_kids(db)
    return render_navigation_page(
        "parent/quests.html", quests=quests, kids=kids, repeats=REPEAT_CHOICES,
        assigned_tasks=assigned, shared_tasks=shared, claim_scope=member_scope() if preview_layout() else "",
    )


@bp.post("/quests/<quest_id>/submit")
@parent_required
def submit_for_child(quest_id):
    destination = safe_next(url_for("parent.quests"))
    if unavailable := form_unavailable(destination):
        return unavailable
    key = request.form.get("idempotency_key", "")
    if (not compare_digest(request.form.get("member_scope", "").encode(), member_scope().encode())
            or not fullmatch(r"[0-9a-f]{32}", key)):
        flash("提交表单已过期，请刷新后重试。", "warn")
        return form_result(destination, accepted=False)

    db = get_db()
    child = get_user(db, request.form.get("kid_id"))
    quest = get_quest(db, quest_id)
    if not child or child.get("role") != "kid" or child.get("status") == "inactive":
        flash("找不到这个孩子。", "error")
        return form_result(destination, accepted=False)
    if not quest:
        flash("该任务已下架。", "error")
        return form_result(destination, accepted=False)
    claim, error = claim_quest(
        db, quest, child, local_now(), key, parent=g.user,
        expected_period=request.form.get("period"), submit_note=request.form.get("submit_note", ""),
    )
    if error:
        flash(error, "warn")
    elif not claim.get("replayed"):
        notify_claim_waiting(db, child, quest, claim, parent=g.user)
        flash("已代为提交，等待审核。", "success")
    return form_result(destination, accepted=not error)


def _quest_audience(db, quest=None):
    """Only an explicit all-children selection may clear the preview form's audience."""
    assigned = [oid(value) for value in request.form.getlist("assigned_to")]
    everyone = request.form.get("all_children") == "1"
    if everyone and assigned:
        return None
    if not assigned:
        # The classic form and older clients have no explicit all-children control.
        return [] if everyone or "audience_required" not in request.form else None
    allowed = {kid["_id"] for kid in list_kids(db)}
    if quest:
        allowed.update(quest.get("assigned_to") or [])
    if any(not kid or kid not in allowed for kid in assigned):
        return None
    return list(dict.fromkeys(assigned))


@bp.post("/quests")
@parent_required
def create_quest():
    destination = safe_next(url_for("parent.quests"))
    if unavailable := form_unavailable(destination):
        return unavailable
    db = get_db()
    title = request.form.get("title", "").strip()[:80]
    if not title:
        flash("请填写任务名称。", "error")
        return form_result(destination, accepted=False)

    repeat = request.form.get("repeat", "daily")
    assigned = _quest_audience(db)
    if assigned is None:
        flash(translate("请选择分配对象"), "error")
        return form_result(destination, accepted=False)
    db.quests.insert_one({
        "title": title,
        "emoji": (request.form.get("emoji", "").strip() or "⭐")[:4],
        "points": as_int(request.form.get("points"), default=5, low=1, high=1000),
        "repeat": repeat if repeat in REPEAT_CHOICES else "daily",
        "times_per_period": as_int(request.form.get("times_per_period"),
                                   default=1, low=1, high=20),
        "description": request.form.get("description", "").strip()[:240],
        "subtasks": parse_subtasks(request.form.get("subtasks", "")),
        "assigned_to": assigned,
        "active": True,
    })
    flash(f"已添加任务「{title}」。", "success")
    return form_result(destination, accepted=True)


@bp.post("/quests/<quest_id>")
@parent_required
def update_quest(quest_id):
    destination = safe_next(url_for("parent.quests"))
    if unavailable := form_unavailable(destination):
        return unavailable
    db = get_db()
    quest = get_quest(db, quest_id)
    if not quest:
        flash("Couldn't find that quest.", "error")
        return form_result(destination, accepted=False)

    action = request.form.get("action")
    if action == "toggle":
        db.quests.update_one({"_id": quest["_id"]},
                             {"$set": {"active": not quest.get("active", True)}})
        flash(f"'{quest['title']}' is now "
              f"{'paused' if quest.get('active') else 'active'}.", "info")
    elif action == "delete":
        db.quests.delete_one({"_id": quest["_id"]})
        db.quest_claims.delete_many({"quest_id": quest["_id"], "status": "pending"})
        flash(f"Removed '{quest['title']}'.", "info")
    else:
        repeat = request.form.get("repeat", quest.get("repeat", "daily"))
        assigned = _quest_audience(db, quest)
        if assigned is None:
            flash(translate("请选择分配对象"), "error")
            return form_result(destination, accepted=False)
        db.quests.update_one({"_id": quest["_id"]}, {"$set": {
            "title": request.form.get("title", quest["title"]).strip()[:80] or quest["title"],
            "emoji": (request.form.get("emoji", "").strip() or "⭐")[:4],
            "points": as_int(request.form.get("points"), default=quest["points"], low=1, high=1000),
            "repeat": repeat if repeat in REPEAT_CHOICES else "daily",
            "times_per_period": as_int(request.form.get("times_per_period"),
                                       default=quest.get("times_per_period", 1),
                                       low=1, high=20),
            "description": request.form.get("description", "").strip()[:240],
            "subtasks": parse_subtasks(request.form.get("subtasks", ""),
                                       quest.get("subtasks")),
            "assigned_to": assigned,
        }})
        flash(f"Updated '{quest['title']}'.", "success")
    return form_result(destination, accepted=True)


# ---------------------------------------------------------------------------
# family
# ---------------------------------------------------------------------------

@bp.route("/family", methods=["GET", "POST"])
@parent_required
def family():
    db = get_db()
    policy = registry().feature_policies.find_one({"_id": "family_invites"}) or {}
    can_invite = g.is_family_parent and policy.get("enabled", True)
    claim_id = None
    code = None
    if request.method == "POST":
        if not g.is_family_parent:
            abort(403)
        if request.form.get("action") == "link_parent":
            claim_id = oid(request.form.get("parent_id"))
            if claim_id is None:
                abort(400)
        elif request.form.get("action") != "invite":
            abort(400)
        if not can_invite:
            return "家庭邀请暂时停用。", 503
        if _rate_limited(registry(), "family-invitations", str(g.account["_id"]), limit=12):
            abort(429)
        try:
            code = issue_invitation(g.family_id, g.account["_id"], parent_id=claim_id)
        except ValueError as error:
            flash(str(error), "error")

    pending = []
    if g.is_family_parent:
        pending = registry().family_invitations.find({
            "family_id": g.family_id, "issued_by": g.account["_id"],
            "status": "open", "expires_at": {"$gt": now()},
        }).sort("issued_at", -1).limit(30)
    kids = list_kids(db, include_inactive=g.is_family_parent)
    pets = {pet["kid_id"]: pet for pet in db.pets.find(
        {"is_active": True, "kid_id": {"$in": [kid["_id"] for kid in kids]}},
        {"kid_id": 1, "name": 1, "hp": 1},
    )}
    parents = [p for p in list_parents(db) if p.get("status") != "inactive"]
    managed_names = {p["_id"]: p["name"] for p in parents if p.get("managed_parent")}
    return render_navigation_page(
        "parent/family.html", kids=kids, pets=pets, parents=parents,
        invite_hours=invitation_hours(policy), managed_names=managed_names, claim_name=managed_names.get(claim_id),
        avatars=AVATARS, colors=COLORS, can_invite=can_invite, code=code, pending=pending,
    )


@bp.post("/family/invites/<invite_id>/revoke")
@parent_required
def revoke_invitation(invite_id):
    if not g.is_family_parent:
        abort(403)
    registry().family_invitations.update_one(
        {"_id": invite_id, "family_id": g.family_id, "issued_by": g.account["_id"], "status": "open"},
        {"$set": {"status": "revoked"}},
    )
    return redirect(url_for("parent.family", _anchor="family-invitations"))


@bp.post("/family/kids")
@parent_required
def add_kid():
    if not g.is_family_parent:
        abort(403)
    db = get_db()
    name = request.form.get("name", "").strip()[:40]
    if not name:
        flash("请填写孩子姓名。", "error")
        return redirect(url_for("parent.family"))

    pin = request.form.get("pin", "").strip()
    if not valid_pin(pin):
        flash("请设置 4 至 6 位数字 PIN。", "error")
        return redirect(url_for("parent.family"))

    create_kid(db, name,
               request.form.get("avatar") or AVATARS[0],
               request.form.get("color") or COLORS[0][1],
               pin=pin or None,
               points=as_int(request.form.get("points"), default=0, low=0, high=100000),
               actor=g.user)
    db.audit_logs.insert_one({
        "actor_id": g.user["_id"], "actor_role": "parent", "action": "kid.created",
        "target_type": "user", "target_id": name,
        "reason": "添加家庭成员", "created_at": __import__("datetime").datetime.now(
            __import__("datetime").timezone.utc),
    })
    flash(f"已添加 {name}，可从首页登录。", "success")
    return redirect(url_for("parent.family"))


@bp.post("/family/kids/<kid_id>")
@parent_required
def update_kid(kid_id):
    if not g.is_family_parent:
        abort(403)
    db = get_db()
    kid = get_user(db, kid_id)
    if not kid or kid["role"] != "kid":
        flash("Couldn't find that child.", "error")
        return redirect(url_for("parent.family"))

    action = request.form.get("action")
    if action in ("deactivate", "delete", "restore"):
        restore = action == "restore"

        def change_status(tx):
            # Invalidate even sessions that have not been used since deactivation.
            result = db.users.update_one(
                {"_id": kid["_id"], "role": "kid",
                 "status": "inactive" if restore else {"$ne": "inactive"}},
                {"$set": {"status": "active" if restore else "inactive"}, "$inc": {"auth_version": 1}},
                session=tx,
            )
            if not result.modified_count:
                return False
            db.audit_logs.insert_one({
                "actor_id": g.user["_id"], "actor_role": "parent",
                "action": "kid.restored" if restore else "kid.deactivated",
                "target_type": "user", "target_id": str(kid["_id"]),
                "reason": "家长恢复儿童账户" if restore else "家长停用儿童账户", "created_at": now(),
            }, session=tx)
            return True

        with db.client.start_session() as tx:
            changed = tx.with_transaction(change_status)
        if changed:
            if restore:
                flash(f"已恢复 {kid['name']} 的账户。", "success")
            else:
                flash(f"已停用 {kid['name']} 的账户，积分及历史记录已保留。", "info")
        return redirect(url_for("parent.family"))

    if action == "pin":
        pin = request.form.get("pin", "").strip()
        if not valid_pin(pin):
            flash("PIN 必须为 4 至 6 位数字。", "error")
        else:
            set_kid_pin(db, kid["_id"], pin or None)
            db.audit_logs.insert_one({
                "actor_id": g.user["_id"], "actor_role": "parent",
                "action": "kid.pin.updated", "target_type": "user",
                "target_id": str(kid["_id"]), "reason": "家长重置儿童 PIN",
                "created_at": __import__("datetime").datetime.now(
                    __import__("datetime").timezone.utc),
            })
            flash(f"已更新 {kid['name']} 的 PIN。", "success")
        return redirect(url_for("parent.family"))

    before = {"name": kid.get("name"), "avatar": kid.get("avatar"),
              "color": kid.get("color")}
    after = {
        "name": request.form.get("name", kid["name"]).strip()[:40] or kid["name"],
        "avatar": request.form.get("avatar") or kid.get("avatar"),
        "color": request.form.get("color") or kid.get("color"),
    }
    db.users.update_one({"_id": kid["_id"]}, {"$set": after})
    db.audit_logs.insert_one({
        "actor_id": g.user["_id"], "actor_role": "parent", "action": "kid.updated",
        "target_type": "user", "target_id": str(kid["_id"]),
        "before": before, "after": after, "reason": "更新儿童资料",
        "created_at": __import__("datetime").datetime.now(__import__("datetime").timezone.utc),
    })
    flash("资料已保存。", "success")
    return redirect(url_for("parent.family"))


@bp.post("/family/parents/<user_id>")
@parent_required
def update_parent_access(user_id):
    if not g.is_family_parent:
        abort(403)
    db = get_db()
    parent = db.users.find_one({"_id": oid(user_id), "role": "parent", "status": {"$ne": "inactive"}})
    if not parent:
        abort(404)
    action = request.form.get("action")
    pin = request.form.get("pin", "").strip()
    if action == "remove" and parent["_id"] != g.user["_id"] and not parent.get("managed_parent"):
        root = registry()

        def remove_member(transaction):
            member = root.memberships.find_one_and_delete({
                "family_id": g.family_id, "user_id": parent["_id"], "role": "parent",
            }, session=transaction)
            if not member:
                abort(404)
            db.users.update_one(
                {"_id": parent["_id"]}, {"$set": {"status": "inactive"}, "$inc": {"auth_version": 1}},
                session=transaction,
            )

        with root.client.start_session() as transaction:
            transaction.with_transaction(remove_member)
        flash("已停用家长身份。", "success")
        return redirect(url_for("parent.family"))
    if not (parent.get("managed_parent") or parent["_id"] == g.user["_id"]):
        abort(404)
    destination = (url_for("parent.account", view="pin", _anchor="parent-pin") if action == "pin"
                   else url_for("parent.family"))
    if action == "remove" and parent.get("managed_parent"):
        changes = {"status": "inactive"}
    elif action == "pin" and valid_pin(pin):
        if parent["_id"] == g.user["_id"]:
            if _rate_limited(db, "owner-pin", str(parent["_id"])):
                abort(429)
            if not verify_member_pin(parent, request.form.get("current_pin", "")):
                flash("当前家长 PIN 不正确。", "error")
                return redirect(destination)
        changes = pin_fields(pin)
    else:
        flash("请设置 4 至 6 位数字 PIN。", "error")
        return redirect(destination)
    def update_access(transaction):
        result = db.users.update_one(
            {"_id": parent["_id"], "status": {"$ne": "inactive"}, "pin_hash": parent["pin_hash"],
             "managed_parent": True if parent.get("managed_parent") else {"$ne": True}},
            {"$set": changes, "$inc": {"auth_version": 1}}, session=transaction,
        )
        if result.matched_count and parent.get("managed_parent"):
            registry().family_invitations.update_many(
                {"family_id": g.family_id, "parent_id": parent["_id"], "status": "open"},
                {"$set": {"status": "revoked"}}, session=transaction)
        return result.matched_count

    with registry().client.start_session() as handle:
        matched = handle.with_transaction(update_access)
    if not matched:
        flash("家长访问权限已变更，请刷新后重试。", "error")
        return redirect(destination)
    flash("已更新家长访问权限。", "success")
    return redirect(url_for("public.who") if parent["_id"] == g.user["_id"] else destination)


def _parent_news_copy(item):
    """Render known notification formats in the reader's language, without rewriting history."""
    if item.get("event") != "approval_waiting":
        return item
    title = item.get("title") or ""
    lines = (item.get("body") or "").split("\n")
    emoji, space, rest = title.partition(" ")
    if space and emoji and category(emoji[0]) == "So":
        title = rest
    else:
        emoji = ""

    # Early versions stored the English task summary, including the balance at submission.
    if len(lines) == 4 and lines[-1] == "Approve it in Questly to pay out.":
        quest = fullmatch(r"Quest: (.+) \((daily|weekly|once)\)", lines[0])
        points = fullmatch(r"Worth (\d+) points", lines[1])
        balance = fullmatch(r"(.+) has (-?\d+) points right now", lines[2])
        if not (quest and points and balance and title == f"{balance[1]} finished {quest[1]}"):
            return item
        period = translate({"daily": "每天", "weekly": "每周", "once": "一次"}[quest[2]])
        title = translate("{0} 提交了「{1}」").format(balance[1], quest[1])
        body = translate("{0} · 任务奖励 {1} 积分 · 提交时余额 {2} 积分").format(period, points[1], balance[2])
        kind = "task"
    elif len(lines) == 2 and lines[-1] == "请在 Questly 中审核任务申请。":
        submitter, sep, task = title.partition(" 提交了")
        points = fullmatch(r"任务奖励：(\d+) 积分", lines[0])
        if not (sep and task and points):
            return item
        parent, proxy, child = submitter.partition(" 代 ")
        if proxy:
            title = translate("{0} 代 {1} 提交了「{2}」").format(parent, child, task)
        else:
            title = translate("{0} 提交了「{1}」").format(submitter, task)
        body = translate("任务奖励 {0} 积分 · 审核通过后发放").format(points[1])
        kind = "task"
    elif len(lines) >= 3 and lines[-1] == "请交付奖励，然后在 Questly 中标记为已交付。":
        cost = fullmatch(r"花费：(\d+) 积分", lines[0])
        balance = fullmatch(r"(.+) 还剩 (-?\d+) 积分", lines[1])
        if not (cost and balance):
            return item
        actor, sep, reward = title.partition(" 兑换了 ")
        if not sep or not reward:
            return item
        if actor == balance[1]:
            title = translate("{0} 兑换了「{1}」").format(actor, reward)
        elif actor.endswith(" 为 " + balance[1]):
            parent = actor.removesuffix(" 为 " + balance[1])
            title = translate("{0} 为 {1} 兑换了「{2}」").format(parent, balance[1], reward)
        else:
            return item
        summary = translate("花费 {0} 积分 · 兑换后余额 {1} 积分").format(cost[1], balance[2])
        body = compose(summary, *lines[2:-1], translate("交付奖励后，请在 Questly 中确认。"))
        kind = "reward"
    else:
        return item
    return {**item, "title": title, "body": body, "emoji": emoji, "kind": kind}


@bp.route("/news", methods=["GET", "POST"])
@parent_required
def news():
    return render_news(get_db(), "parent/news.html", _parent_news_copy)


# ---------------------------------------------------------------------------
# your own account
# ---------------------------------------------------------------------------

@bp.route("/account", methods=["GET", "POST"])
def account():
    if not g.account:
        return redirect(url_for("auth.account_setup" if g.huawei_setup else "auth.parent_login"))
    if needs_account_setup(g.account):
        return redirect(url_for("auth.account_setup"))
    if g.user and g.user["role"] != "parent":
        if request.method == "POST":
            abort(403)
        return redirect(url_for("kid.home"))
    if not g.user and not may_update_identity():
        flash("请重新登录以进入系统账号设置。", "error")
        return redirect(url_for("public.who" if g.family_id else "auth.logout_prompt"))

    system_account = g.account if not g.user or g.is_family_parent else None
    if request.method == "POST":
        if not system_account:
            abort(403)
        update_identity()
        if g.user and request.args.get("view") in ("profile", "wechat", "huawei"):
            return redirect(url_for("parent.account", view=request.args["view"]))
        return redirect(url_for("parent.account"))

    view = request.args.get("view", "overview") if g.user else "identity"
    if view not in {"overview", "profile", "pin", "password", "huawei", "wechat",
                     "biometric", "devices", "fingerprint", "face", "identity"}:
        abort(404)
    if g.user and view not in {"overview", "profile"} and not g.is_family_parent:
        abort(403)
    if g.user and view == "identity":
        abort(404)
    if view in {"fingerprint", "face"} and "QuestlyBiometric" not in request.user_agent.string:
        return redirect(url_for("parent.account", view="biometric"))

    managed_parents = []
    if g.is_family_parent and view == "pin":
        managed_parents = get_db().users.find(
            {"role": "parent", "managed_parent": True, "status": {"$ne": "inactive"},
             "_id": {"$ne": g.user["_id"]}}, {"name": 1},
        ).sort("name", 1)
    return render_template("parent/account.html",
                           me=g.user, managed_parents=managed_parents, account_view=view,
                           avatars=PARENT_AVATARS,
                           account=system_account,
                           **(identity_context() if system_account else {}))


@bp.post("/account/profile")
@parent_required
def update_profile():
    name = request.form.get("name", "").strip()
    avatar = request.form.get("avatar")
    if not 1 <= len(name) <= 40 or avatar not in PARENT_AVATARS:
        flash("请检查姓名和头像。", "error")
        return redirect(url_for("parent.account"))
    db = get_db()
    profile = {"name": name, "avatar": avatar}
    contacts = {}
    if "email" in request.form or "phone" in request.form:
        if not g.is_family_parent:
            abort(403)
        if g.account.get("onboarding_required") or g.account.get("phone_verified_at") or g.account.get("email_verified_at"):
            abort(403)
        try:
            contacts = {key: value for key, value in account_contacts(request.form).items()
                        if key in request.form and value != g.account.get(key)}
        except ValueError as error:
            flash(str(error), "error")
            return redirect(url_for("parent.account"))
    if contacts:
        root = registry()
        if _rate_limited(root, "account-contacts", str(g.account["_id"])):
            abort(429)
        if not password_matches(g.account):
            flash("修改手机号或邮箱需要输入正确的当前密码。", "error")
            return redirect(url_for("parent.account"))

        def save(transaction):
            result = root.accounts.update_one(
                {"_id": g.account["_id"], "password_hash": g.account["password_hash"]},
                {"$set": contacts}, session=transaction,
            )
            if result.matched_count:
                db.users.update_one({"_id": g.user["_id"]}, {"$set": profile}, session=transaction)
            return result.matched_count

        try:
            with root.client.start_session() as transaction:
                if not transaction.with_transaction(save):
                    flash("密码已更改，请重新登录。", "error")
                    return redirect(url_for("parent.account"))
        except DuplicateKeyError:
            flash("该手机号或邮箱地址已被使用。", "error")
            return redirect(url_for("parent.account"))
    else:
        db.users.update_one({"_id": g.user["_id"]}, {"$set": profile})
    flash("账号信息已保存。", "success")
    return redirect(url_for("parent.account"))

@bp.post("/account/password")
@parent_required
def change_password():
    if not g.is_family_parent:
        abort(403)
    root = registry()
    if _rate_limited(root, "account-password", str(g.account["_id"])):
        abort(429)
    current = request.form.get("current_password", "")
    new = request.form.get("new_password", "")
    confirm = request.form.get("confirm_password", "")

    if not 0 < len(current) <= 128 or not check_password(g.account, current):
        flash("当前密码不正确。", "error")
    elif new != confirm:
        flash("两次输入的新密码不一致。", "error")
    elif not 8 <= len(new) <= 128:
        flash("新密码须为 8 至 128 个字符。", "error")
    else:
        result = root.accounts.update_one(
            {"_id": g.account["_id"], "password_hash": g.account["password_hash"]},
            {"$set": {"password_hash": generate_password_hash(new)}, "$inc": {"auth_version": 1}},
        )
        if result.matched_count:
            end_account()
            flash("密码已修改，请重新登录。", "success")
            return redirect(url_for("auth.parent_login"))
        flash("密码已更改，请重新登录。", "error")
    return redirect(url_for("parent.account", view="password"))


@bp.route("/theme", methods=["GET", "POST"])
@parent_required
def theme():
    return appearance()
