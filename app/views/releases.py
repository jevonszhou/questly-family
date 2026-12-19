"""Public metadata, authenticated update check and admin-only release workspace."""
import re
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from flask import (Blueprint, abort, current_app, flash, g, jsonify, redirect,
                   request, send_file, url_for)
from itsdangerous import BadSignature, URLSafeTimedSerializer
from pymongo.errors import DuplicateKeyError

from ..db import registry
from ..models import oid
from ..services import releases as rel
from .helpers import harmony_client, harmony_version, parent_required
from .ops import audit, require_ops, _reason

bp = Blueprint("releases", __name__)


def build_number():
    # Optional marker for a future package. Never derive a build from a display version.
    match = re.search(r"\bQuestlyBuild/([1-9][0-9]{0,9})(?:\s|$)", request.user_agent.string)
    if harmony_version() and match and int(match[1]) <= 2147483647:
        return int(match[1])


def family_releases():
    if not current_app.config["RELEASE_CENTER"]:
        return None
    account = g.account["_id"] if g.account and g.is_family_parent else None
    data = rel.visible(registry(), g.locale, build=build_number(), account=account)
    if harmony_client():
        # Keep the installed package next to the running service; undated history stays undated.
        latest = next((r for r in data["releases"] if r["platform"] == "harmony"), None)
        data["releases"].sort(key=lambda r: r["status"] not in ("active", "installed") and r != latest)
    return dict(data, build=build_number())


def public_data():
    if not current_app.config["RELEASE_CENTER"]:
        return jsonify(error={"code": "not_found"}), 404
    query = request.args
    platform = query.get("platform", "web")
    language = query.get("language", "zh_CN")
    build = query.get("build")
    if (language not in ("zh_CN", "en") or set(query) - {"platform", "language", "app_id", "build", "channel"}
            or any(len(query.getlist(k)) != 1 for k in query)
            or query.get("channel", "public") != "public"
            or (build is not None and (not re.fullmatch(r"[1-9][0-9]{0,9}", build) or int(build) > 2147483647))):
        return jsonify(error={"code": "invalid_input"}), 422
    app_id = query.get("app_id", "")
    if platform == "web":
        platform, app_id, build = "harmony", rel.BUNDLE, None
    elif platform not in rel.PLATFORMS or not app_id or len(app_id) > 100:
        platform, app_id, build = "", "", None
    data = rel.visible(registry(), language, platform=platform, app_id=app_id,
                       build=int(build) if build else None)
    if request.endpoint == "releases.config":
        return jsonify(web_version=data["web_version"], update=data["update"],
                       api_version="v1", policy="optional", language=language)
    return jsonify(web_version=data["web_version"], releases=data["releases"], language=language)


bp.add_url_rule("/api/public/v1/releases", "listing", public_data)
bp.add_url_rule("/api/public/v1/client/config", "config", public_data)


@bp.get("/parent/releases/check")
@parent_required
def check_update():
    if not current_app.config["RELEASE_CENTER"] or not harmony_client():
        abort(404)
    return jsonify(family_releases()["update"])


@bp.get("/parent/releases/archive")
@parent_required
def archive():
    return send_file(Path(current_app.root_path).parent / "docs/archive/web-release-notes-before-beta.md",
                     mimetype="text/plain", as_attachment=True)


def stamp(value):
    if not value:
        return ""
    return datetime.strptime(value, "%Y-%m-%dT%H:%M").replace(tzinfo=ZoneInfo("Asia/Shanghai")).isoformat()


def form_record():
    form = request.form
    row = {k: form.get(k, "").strip() for k in ("platform", "app_id", "channel", "version", "date", "url")}
    row.update(build=int(form.get("build", "0")), stage=form.get("stage","published"),
               starts=stamp(form.get("starts")), ends=stamp(form.get("ends")), ancestors=[])
    fields = ["zh_CN", "en", "kind", "scope", "requires"]
    row["notes"] = [dict(zip(fields, values)) for values in
                    zip(*[[v.strip() for v in form.getlist(k)] for k in fields], strict=True)
                    if values[0] or values[1]]
    rel.validate(row, draft=True)
    rel.check(row["stage"] == "published" or (row["stage"] == "history" and
              rel.repository().get(rel.key(row), {}).get("stage") == "history"), "只允许维护可核实的历史记录")
    return row


def signer():
    return URLSafeTimedSerializer(current_app.secret_key, salt="release-preview-v1")


def proof(records, incoming, action, draft_token=""):
    return [g.ops["_id"], rel.digest(records), rel.digest(incoming), action, draft_token]


def workspace(root):
    records = rel.catalog(root)
    manifest = rel.envelope(records)
    drafts = {r["_id"]: r["data"] for r in root.release_drafts.find({})}
    name = request.args.get("edit", "")
    editor = drafts.get(name, records.get(name))
    entries = []
    for ident in sorted(records.keys() | drafts.keys(), reverse=True):
        row = records.get(ident) or drafts[ident]
        entries.append(dict(row, ident=ident, draft=ident in drafts, saved=ident in records,
                            revision=len(row["ancestors"]) + 1))
    result = dict(rows=entries, platforms=rel.PLATFORMS, channels=rel.CHANNELS, kinds=rel.KINDS,
                  release_edit=editor, editing=name, signature=manifest["digest"], revision=manifest["revision"],
                  draft_base=rel.digest(drafts[name]) if name in drafts else "",
                  initial=not root.release_catalog.find_one({"_id": "v1"}, {"_id": 1}),
                  stamp_local=lambda x: datetime.fromisoformat(x).astimezone(ZoneInfo("Asia/Shanghai")).strftime(
                      "%Y-%m-%dT%H:%M") if x else "")
    if editor and editor["channel"] == "invite":
        result["grants"] = list(root.release_access.find({"release": name}, {"account": 1}))
    if request.method == "POST":
        action = request.form.get("action")
        draft_token = ""
        try:
            if action == "import":
                upload = request.files.get("manifest")
                rel.check(upload, "请选择清单")
                incoming = rel.unpack(upload.read(rel.MAX_BYTES + 1))
            elif action == "migrate":
                incoming = rel.repository()
                # Only seed missing history; do not roll back an already managed build.
                incoming = {k:records.get(k, r) for k,r in incoming.items()}
            elif action in ("save", "withdraw"):
                if request.form.get("base") != manifest["digest"]:
                    raise rel.Conflict("清单已更改，请重新查看后再操作")
                if action == "withdraw":
                    original = records.get(request.form.get("ident"))
                    rel.check(original and original["platform"] != "web", "不能撤回仓库中的 Web 版本")
                    row = dict(original, stage="withdrawn")
                else:
                    row = form_record()
                    name = rel.key(row)
                    draft_token = rel.digest(drafts[name]) if name in drafts else ""
                    rel.check(request.form.get("draft_base","") == draft_token, "草稿已更改，请重新打开该记录")
                    original = records.get(rel.key(row))
                    rel.check(not request.form.get("ident") or request.form["ident"] == rel.key(row),
                              "更换构建或渠道请新建记录")
                    # Preserve submitted text when a translation or channel field is missing.
                    result.update(release_edit=row, editing=request.form.get("ident") or "new", draft_base=draft_token)
                incoming = {rel.key(row): rel.revise(original, row)}
            else:
                abort(400)
            merged, changed = rel.merge(records, incoming)
            result.update(delta=[(k, records.get(k), merged[k]) for k in changed],
                          inspection=[(k, incoming[k]) for k in incoming],
                          raw=rel.canonical(rel.envelope(incoming)), action=action,
                          result_digest=rel.envelope(merged)["digest"],
                          ticket=signer().dumps(proof(records, incoming, action, draft_token)))
        except ValueError as error:
            flash(f"无法预览 · {error}", "error")
    return result


@bp.get("/ops/releases/manifest")
@require_ops("admin")
def export():
    data = rel.envelope(rel.catalog(registry()))
    return current_app.response_class(rel.canonical(data), mimetype="application/json", headers={
        "Content-Disposition": f'attachment; filename="questly-releases-{data["revision"]}.json"'})


@bp.post("/ops/releases")
@require_ops("admin")
def apply():
    root = registry()
    reason = _reason()
    form = request.form
    action = form.get("action")
    ident = form.get("ident", "")

    def commit(tx):
        records = rel.catalog(root, tx)
        if action == "draft":
            row = form_record()
            name = rel.key(row)
            rel.check(not ident or name == ident, "更换构建或渠道请新建记录")
            draft = root.release_drafts.find_one({"_id": name}, session=tx)
            rel.check(form.get("base") == rel.envelope(records)["digest"] and
                      form.get("draft_base", "") == (rel.digest(draft["data"]) if draft else ""), "记录已更改，请刷新")
            root.release_drafts.replace_one({"_id": name}, {"data": row}, upsert=True, session=tx)
            audit("release:draft", name, reason, transaction=tx)
            return "草稿已保存，用户仍看到上次发布的内容。"
        if action in ("grant", "revoke"):
            row = records.get(ident)
            account = oid(form.get("account", ""))
            rel.check(row and row["channel"] == "invite" and account and
                      form.get("base") == rel.envelope(records)["digest"], "请确认邀请记录和账号编号")
            grant = {"_id": f"{ident}:{account}", "release": ident, "account": account,
                     "revision": rel.digest(row)}
            if action == "grant":
                rel.check(row["stage"] == "published" and form.get("verified") == "yes" and
                          root.accounts.find_one({"_id": account, "status": {"$ne": "disabled"}}, session=tx),
                          "请先核实本站账号及受邀资格")
                root.release_access.replace_one({"_id": grant["_id"]}, grant, upsert=True, session=tx)
            else:
                root.release_access.delete_one({"_id": grant["_id"]}, session=tx)
            audit("release:" + action, grant["_id"], reason, transaction=tx)
            return "本站受邀资格已更新。"
        rel.check(action in ("migrate", "import", "save", "withdraw"))
        incoming = rel.unpack(form.get("manifest", "").encode())
        token = signer().loads(form.get("ticket", ""), max_age=900)
        draft_token = ""
        if action == "save":
            draft = root.release_drafts.find_one({"_id": next(iter(incoming))}, session=tx)
            draft_token = rel.digest(draft["data"]) if draft else ""
        if token != proof(records, incoming, action, draft_token):
            raise rel.Conflict("预览已失效或清单已更改，请重新预览")
        merged, changed = rel.merge(records, incoming)
        prior = root.release_catalog.find_one({"_id": "v1"}, session=tx)
        data = rel.envelope(merged)
        if prior and prior["digest"] == data["digest"] and not draft_token:
            return "清单一致，无需重复导入。"
        backup = rel.envelope(records)
        root.release_backups.update_one({"_id": backup["digest"]}, {"$setOnInsert": backup}, upsert=True, session=tx)
        root.release_catalog.replace_one({"_id": "v1"}, data, upsert=True, session=tx)
        if action == "save" and draft_token:
            root.release_drafts.delete_one({"_id": next(iter(incoming))}, session=tx)
        for name in changed:
            if merged[name]["channel"] == "invite":
                root.release_access.delete_many({"release": name}, session=tx)
        audit("release:" + action, data["digest"], reason, transaction=tx)
        return f"已核对 {len(merged)} 条记录，清单已保存。"

    try:
        with root.client.start_session() as handle:
            flash(handle.with_transaction(commit), "success")
    except (ValueError, BadSignature, DuplicateKeyError) as exc:
        flash(str(exc) if isinstance(exc, ValueError) and not isinstance(exc, BadSignature)
              else "清单已更改或预览已过期，请刷新并重新预览。", "error")
    return redirect(url_for("ops.home", section="releases", **({"edit":ident} if ident else {})))
