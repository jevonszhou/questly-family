"""Versioned management resources. Only safe fields enter representations and audit snapshots."""
import hashlib
import json
import re

from bson import ObjectId
from flask import abort, g, jsonify

from ...db import MAX_MANUAL_DELTA, get_db, registry
from ...families import pin_fields, valid_pin
from ...i18n import LANGUAGES
from ...models import (REPEAT_CHOICES, STOCK_PERIODS, STOCK_SCOPES, create_kid, now, oid,
                       parse_subtasks, stock_mode)
from ...services.pets import (PET_POINT_KINDS, active_pet, adjust_pet_hp, adopt_pet,
                              pet_rules_for, update_pet_rules)
from ...services.points import manual_rules
from ..parent import _stock_fields, _stock_identity, _timezone_options, hp_thresholds
from . import before_id, bp, child_for, limit, payload, problem, require_role, text, view


class Stale(Exception):
    pass


@bp.errorhandler(Stale)
def changed(_error):
    return problem(409, "version_changed")


def number(data, key, low, high):
    value = data.get(key)
    if type(value) is not int or not low <= value <= high:
        abort(422)
    return value


def choice(data, field, values):
    value = data.get(field)
    if not isinstance(value, str) or value not in values:
        abort(422)
    return value


def versioned(record, revision=0):
    raw = json.dumps([str(g.family_id), record, revision], sort_keys=True)
    return dict(record, version=hashlib.sha256(raw.encode()).hexdigest())


def verify(data, current):
    if not re.fullmatch("[a-f0-9]{64}", text(data, "version", 64, required=True)):
        abort(422)
    if current["version"] != data["version"]:
        raise Stale()


def audit(db, tx, kind, target, before, after, reason):
    db.audit_logs.insert_one(dict(
        actor_id=g.user["_id"], actor_role=g.user["role"], action=kind + (".updated" if before else ".created"),
        source="api", family_id=g.family_id, target_type=kind, target_id=str(target), before=before, after=after,
        reason=reason, created_at=now()), session=tx)


def mutate(callback):
    data = payload()
    reason = text(data, "reason", 240, required=True)
    db = get_db()
    with db.client.start_session() as tx:
        result = tx.with_transaction(lambda session: callback(db, session, data, reason))
    return jsonify(result)


def require_manager():
    require_role("parent")
    if not g.is_family_parent:
        abort(403)


def settings(db, tx=None):
    return db.family_settings.find_one({"_id": "family"}, session=tx)


def family_values(row):
    return versioned(view.fields(row, "family_name", "timezone", "default_locale"), row.get("family_revision"))


@bp.get("/parent/family")
def family_settings():
    require_role("parent")
    return jsonify(family_values(settings(get_db())))


@bp.put("/parent/family")
def edit_family():
    require_manager()

    def save(db, tx, data, reason):
        before = family_values(settings(db, tx))
        verify(data, before)
        fields = dict(family_name=text(data, "family_name", 80, required=True),
                      timezone=choice(data, "timezone", _timezone_options()),
                      default_locale=choice(data, "default_locale", LANGUAGES))
        db.family_settings.update_one({"_id": "family"}, {"$set": dict(fields, updated_at=now(),
                                      updated_by=g.user["_id"]), "$inc": {"family_revision": 1}}, session=tx)
        after = family_values(settings(db, tx))
        audit(db, tx, "family_settings", "family", before, after, reason)
        return after
    return mutate(save)


def member(row):
    return versioned(dict(id=str(row["_id"]), status=row.get("status", "active"),
                          managed_parent=bool(row.get("managed_parent")),
                          **view.fields(row, "name", "avatar", "color", "role")),
                     [row.get("profile_revision"), row.get("auth_version")])


def listing(collection, representation, where=None):
    size = limit()
    cursor = oid(before_id())
    query = dict(where or {})
    if cursor:
        if not collection.find_one(dict(query, _id=cursor), {"_id": 1}):
            abort(404)
        query["_id"] = {"$lt": cursor}
    rows = list(collection.find(query).sort("_id", -1).limit(size + 1))
    return jsonify(items=[representation(row) for row in rows[:size]],
                   next_cursor=str(rows[size-1]["_id"]) if len(rows) > size else None)


@bp.get("/parent/members")
def family_members():
    require_manager()
    return listing(get_db().users, member, {"role": {"$in": ["kid", "parent"]}})


def profile(data):
    fields = {"name": text(data, "name", 40, required=True)}
    if "avatar" in data:
        fields["avatar"] = text(data, "avatar", 16, required=True)
    if "color" in data:
        fields["color"] = text(data, "color", 7)
        if not re.fullmatch("#[0-9A-Fa-f]{6}", fields["color"]):
            abort(422)
    if "pin" in data and (not isinstance(data["pin"], str) or not valid_pin(data["pin"])):
        abort(422)
    return fields


@bp.post("/parent/members")
def add_member():
    require_manager()

    def save(db, tx, data, reason):
        fields = profile(data)
        if (set(data) - {"name", "avatar", "color", "pin", "points", "role", "reason"}
                or "pin" not in data or data.get("role", "kid") != "kid"):
            abort(422)
        ident = create_kid(db, fields["name"], fields.get("avatar"), fields.get("color"),
                           pin=data["pin"], points=number(data, "points", 0, 100000) if "points" in data else 0,
                           actor=g.user, session=tx)
        after = member(db.users.find_one(ident, session=tx))
        audit(db, tx, "kid", ident, None, after, reason)
        return after
    return mutate(save)


def parent_access(db, tx, parent, data, before, reason):
    # Match the family page. Personal credentials and the family owner cannot
    # be replaced through a member-management operation.
    ident = parent["_id"]
    if parent.get("status") == "inactive" or ident == g.user["_id"]:
        abort(403)
    root = registry()
    changes = set(data) - {"reason", "version"}
    if changes == {"status"} and data["status"] == "inactive":
        if not parent.get("managed_parent"):
            membership = root.memberships.find_one_and_delete(
                {"family_id": g.family_id, "user_id": ident, "role": "parent"}, session=tx)
            if not membership:
                abort(403)
        fields = {"status": "inactive"}
    elif changes == {"pin"} and parent.get("managed_parent"):
        if not isinstance(data["pin"], str) or not valid_pin(data["pin"]):
            abort(422)
        fields = pin_fields(data["pin"])
    else:
        abort(422)
    db.users.update_one({"_id": ident}, {"$set": fields, "$inc": {"auth_version": 1}}, session=tx)
    if parent.get("managed_parent"):
        root.family_invitations.update_many(
            {"family_id": g.family_id, "parent_id": ident, "status": "open"},
            {"$set": {"status": "revoked"}}, session=tx)
    after = member(db.users.find_one(ident, session=tx))
    audit(db, tx, "parent.pin" if "pin" in changes else "parent.access", ident, before, after, reason)
    return after


@bp.put("/parent/members/<member_id>")
def edit_member(member_id):
    require_manager()

    def save(db, tx, data, reason):
        record = db.users.find_one({"_id": oid(member_id), "role": {"$in": ["parent", "kid"]}}, session=tx)
        if not record:
            abort(404)
        before = member(record)
        verify(data, before)
        if record["role"] == "parent":
            return parent_access(db, tx, record, data, before, reason)
        kid = record
        if set(data) - {"name", "avatar", "color", "pin", "status", "reason", "version"}:
            abort(422)
        fields = profile(data)
        if "pin" in data:
            fields.update(pin_fields(data["pin"]))
        if "status" in data:
            fields["status"] = choice(data, "status", ("active", "inactive"))
        inc = {"profile_revision": 1}
        if "pin" in data or fields.get("status", before["status"]) != before["status"]:
            inc["auth_version"] = 1
        db.users.update_one({"_id": kid["_id"]}, {"$set": fields, "$inc": inc}, session=tx)
        after = member(db.users.find_one(kid["_id"], session=tx))
        audit(db, tx, "kid", member_id, before, after, reason)
        if "pin" in data:
            audit(db, tx, "kid.pin", member_id, {"set": bool(kid.get("pin_hash"))}, {"set": True}, reason)
        return after
    return mutate(save)


def catalog(table):
    if table not in ("quests", "rewards"):
        abort(404)
    return get_db()[table]


def product(row, tasks):
    fields = dict(id=str(row["_id"]), title=row["title"], active=row.get("active", True),
                  description=row.get("description", ""), emoji=row.get("emoji", "⭐" if tasks else "🎁"))
    if tasks:
        fields.update(points=row["points"], repeat=row.get("repeat", "daily"),
                      times_per_period=row.get("times_per_period", 1),
                      assigned_to=[str(k) for k in row.get("assigned_to") or []],
                      subtasks=[step["text"] for step in row.get("subtasks") or []])
    else:
        fields.update(stock_mode=stock_mode(row), **view.fields(row, "cost", "stock", "stock_limit",
                                                               "stock_scope", "stock_period"))
    return versioned(fields, row.get("config_revision") if tasks else row.get("stock_revision"))


@bp.get("/parent/catalog/<table>")
def list_config(table):
    require_role("parent")
    return listing(catalog(table), lambda row: product(row, table == "quests"))


def task_config(db, tx, data, previous):
    assigned, steps = data.get("assigned_to"), data.get("subtasks", [])
    if (not isinstance(assigned, list) or not isinstance(steps, list) or len(steps) > 12
            or any(not isinstance(s, str) or not 1 <= len(s.strip()) <= 120 or len(s.splitlines()) != 1 for s in steps)):
        abort(422)
    ids = [oid(i) for i in assigned]
    allowed = {r["_id"] for r in db.users.find({"role": "kid", "status": {"$ne": "inactive"}}, {"_id": 1}, session=tx)}
    if len(set(ids)) != len(ids) or set(ids) - allowed - set(previous.get("assigned_to") or []):
        abort(422)
    subtasks = parse_subtasks("\n".join(steps), previous.get("subtasks"))
    if len(subtasks) != len(steps):
        abort(422)
    return dict(points=number(data, "points", 1, 1000), repeat=choice(data, "repeat", REPEAT_CHOICES),
                times_per_period=number(data, "times_per_period", 1, 20), assigned_to=ids, subtasks=subtasks)


def reward_config(data, previous):
    mode = choice(data, "stock_mode", ("fixed", "periodic", "unlimited"))
    if mode == "fixed":
        number(data, "stock", 0, 9999)
    if mode == "periodic":
        number(data, "stock_limit", 1, 999)
        choice(data, "stock_period", STOCK_PERIODS)
        choice(data, "stock_scope", STOCK_SCOPES)
    fields = _stock_fields(data, previous)
    generation = previous.get("stock_generation", 0)
    if not previous or _stock_identity(previous) != _stock_identity(fields):
        generation += 1
    return dict(fields, cost=number(data, "cost", 1, 100000), stock_generation=generation)


def save_product(table, item_id=None):
    require_role("parent")
    collection = catalog(table)
    tasks = table == "quests"

    def save(db, tx, data, reason):
        previous = {}
        if item_id:
            previous = collection.find_one({"_id": oid(item_id)}, session=tx)
            if not previous:
                abort(404)
            verify(data, product(previous, tasks))
        fields = dict(title=text(data, "title", 80, required=True), description=text(data, "description", 240),
                      emoji=text(data, "emoji", 4) or ("⭐" if tasks else "🎁"), active=data.get("active", True))
        if type(fields["active"]) is not bool:
            abort(422)
        fields.update(task_config(db, tx, data, previous) if tasks else reward_config(data, previous))
        revision = "config_revision" if tasks else "stock_revision"
        ident = previous["_id"] if previous else ObjectId()
        if previous:
            collection.update_one({"_id": ident}, {"$set": fields, "$inc": {revision: 1}}, session=tx)
        else:
            collection.insert_one(dict(fields, _id=ident, created_at=now(), **{revision: 1}), session=tx)
        after = product(collection.find_one(ident, session=tx), tasks)
        audit(db, tx, table, ident, product(previous, tasks) if previous else None, after, reason)
        return after
    return mutate(save)


@bp.post("/parent/catalog/<table>")
def add_product(table):
    return save_product(table)


@bp.put("/parent/catalog/<table>/<item_id>")
def edit_product(table, item_id):
    return save_product(table, item_id)


def point_settings(db, tx=None):
    rules = pet_rules_for(db, session=tx)
    return versioned(dict(**manual_rules(db, tx), **view.fields(rules, "enabled", "max_hp", "ratio_numerator",
                                                               "ratio_denominator", "apply_kinds")),
                     settings(db, tx).get("rules_revision"))


@bp.get("/parent/points-rules")
def get_rules():
    require_role("parent")
    return jsonify(point_settings(get_db()))


@bp.put("/parent/points-rules")
def save_rules():
    require_role("parent")

    def save(db, tx, data, reason):
        before = point_settings(db, tx)
        verify(data, before)
        kinds = data.get("apply_kinds")
        if (not isinstance(kinds, list) or any(not isinstance(k, str) or k not in PET_POINT_KINDS for k in kinds)
                or len(kinds) != len(set(kinds)) or type(data.get("enabled")) is not bool):
            abort(422)
        maximum = number(data, "max_hp", 1, 10000)
        rules = dict(enabled=data["enabled"], max_hp=maximum, apply_kinds=kinds, thresholds=hp_thresholds(maximum),
                     ratio_numerator=number(data, "ratio_numerator", 0, 1000),
                     ratio_denominator=number(data, "ratio_denominator", 1, 1000))
        manual = dict(max_manual_delta=number(data, "max_manual_delta", 0, MAX_MANUAL_DELTA),
                      min_balance=number(data, "min_balance", 0, 2**31-1), allow_negative_balance=False)
        if any(rules[k] != before[k] for k in rules if k != "thresholds"):
            ok, _ = update_pet_rules(db, g.user, rules, reason, session=tx)
            if not ok:
                abort(422)
        db.family_settings.update_one({"_id": "family"}, {"$set": {"points_rules": manual},
                                      "$inc": {"rules_revision": 1}}, session=tx)
        after = point_settings(db, tx)
        audit(db, tx, "points_rules", "family", before, after, reason)
        return after
    return mutate(save)


def pet_value(db, kid, tx=None):
    pet = active_pet(db, kid["_id"], session=tx)
    if not pet:
        abort(404)
    return versioned(dict(id=str(pet["_id"]), **view.fields(pet, "kid_id", "species", "name", "hp",
                                                           "max_hp", "status", "level", "xp")), pet.get("version"))


@bp.get("/pet")
def pet_detail():
    db = get_db()
    return jsonify(pet_value(db, child_for(db)))


@bp.put("/parent/kids/<kid_id>/pet")
def change_pet(kid_id):
    require_role("parent")
    child = child_for(get_db(), kid_id=kid_id)

    def save(db, tx, data, reason):
        before = pet_value(db, child, tx)
        verify(data, before)
        action = choice(data, "action", ("adjust", "adopt", "customize"))
        if action == "adjust":
            delta = number(data, "delta", -10000, 10000)
            event, _ = adjust_pet_hp(db, child, delta, reason, g.user, session=tx)
            if not event:
                abort(422)
        else:
            name = text(data, "name", 40, required=True)
            species = choice(data, "species", ("cat", "dog", "rabbit", "dinosaur"))
            if action == "adopt":
                adopt_pet(db, child, name, species, g.user, session=tx, reason=reason)
            else:
                db.pets.update_one({"_id": oid(before["id"])}, {"$set": dict(name=name, species=species,
                                   avatar_key=species, updated_at=now()), "$inc": {"version": 1}}, session=tx)
                audit(db, tx, "pet", before["id"], before, pet_value(db, child, tx), reason)
        return pet_value(db, child, tx)
    return mutate(save)
