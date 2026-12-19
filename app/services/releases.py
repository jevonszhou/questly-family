"""Release metadata. Family records and site-specific access never travel in a manifest."""
import hashlib
import json
import re
from copy import deepcopy
from datetime import date, datetime, timezone
from urllib.parse import urlsplit

from ..i18n import ENGLISH
from ..version import HARMONY_RELEASES, RELEASE_NOTES, VERSION_LABEL

BUNDLE = "com.questly.family"
PLATFORMS = {"harmony": "鸿蒙应用", "android": "Android", "ios": "iOS"}
CHANNELS = {"public": "正式渠道", "invite": "邀请测试"}
KINDS = {"new": "新增", "improved": "优化", "fixed": "修复", "notice": "说明"}
STORES = {"harmony": {"appgallery.huawei.com", "appgallery.cloud.huawei.com"},
          "android": {"play.google.com"}, "ios": {"apps.apple.com"}}
MAX_BYTES = 400_000
SCHEMA = "questly-releases/1"


class Conflict(ValueError):
    pass


def canonical(data):
    return json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def digest(data):
    return hashlib.sha256(canonical(data).encode()).hexdigest()


def check(ok, message="清单格式或字段无效"):
    if not ok:
        raise ValueError(message)


def key(row):
    if row["platform"] == "web":
        return "web:" + row["version"]
    return f"{row['platform']}:{row['app_id']}:{row['build']}:{row['channel']}"


def notes(items):
    return [{"kind": "notice", "zh_CN": text, "en": ENGLISH.get(text, ""),
             "scope": "all", "requires": ""} for text in items]


def repository():
    """A read-only baseline. Never infer a release date/channel from an APK or a Web date."""
    rows = []
    for version, day, changes in RELEASE_NOTES:
        rows.append(dict(platform="web", version=version, build=None, app_id="", channel="public",
                         stage="published", date=day.isoformat(), starts="", ends="", url="",
                         notes=notes(changes), ancestors=[]))
    builds = {"1.0.28": 1000028, "1.0.29": 1000029}
    for version, changes in HARMONY_RELEASES.values():
        rows.append(dict(platform="harmony", version=version, build=builds[version], app_id=BUNDLE,
                         channel="public", stage="history", date="", starts="", ends="", url="",
                         notes=notes(changes), ancestors=[]))
    return {key(r): r for r in rows}


def validate_text(value, maximum):
    check(type(value) is str and len(value) <= maximum and value == value.strip()
          and all(ch >= " " or ch == "\n" for ch in value), "文字格式或长度有误")


def validate(row, *, draft=False):
    check(type(row) is dict and set(row) == {
        "platform", "app_id", "build", "channel", "version", "date", "starts", "ends",
        "url", "stage", "notes", "ancestors"})
    for name in ("platform", "app_id", "channel", "version", "date", "starts", "ends", "url", "stage"):
        validate_text(row[name], 240 if name == "url" else 100)
    check(type(row["ancestors"]) is list and len(row["ancestors"]) <= 1000 and
          all(isinstance(h, str) and re.fullmatch("[a-f0-9]{64}", h) for h in row["ancestors"]))
    changes = row["notes"]
    check(type(changes) is list and 1 <= len(changes) <= 40, "请填写 1 至 40 条变更")
    seen = set()
    for item in changes:
        check(type(item) is dict and set(item) == {"kind", "scope", "requires", "zh_CN", "en"})
        for field, text in item.items():
            validate_text(text, 800 if field in ("zh_CN", "en") else 100)
        check(item["scope"] in ("all", "parent", "kid") and item["kind"] in KINDS)
        check(draft or (item["zh_CN"] and item["en"]), "缺少中英文说明，只能保存草稿")
        for lang in ("zh_CN", "en"):
            if item[lang]:
                token = (lang, item[lang].casefold())
                check(token not in seen, "同一发布记录中有重复的变更")
                seen.add(token)
    if row["platform"] == "web":
        check(row["build"] is None and row["app_id"] == "" and row["stage"] == "published"
              and row["channel"] == "public" and not any(row[k] for k in ("url", "starts", "ends")))
        check(re.fullmatch(r"\d{1,6}(\.\d{1,6}){2}( Beta)?", row["version"]) and
              date.fromisoformat(row["date"]).isoformat() == row["date"])
        return
    check(row["platform"] in PLATFORMS and row["channel"] in CHANNELS)
    check(re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*(\.[A-Za-z0-9_-]+)+", row["app_id"]), "应用标识无效")
    check(type(row["build"]) is int and 0 < row["build"] <= 2147483647, "构建号无效")
    check(re.fullmatch(r"[0-9]{1,6}(\.[0-9]{1,6}){2}([ -][a-zA-Z0-9.-]{1,20})?", row["version"]), "版本名无效")
    check(row["stage"] in ("published", "withdrawn", "history"))
    if row["stage"] == "history":
        check(row["channel"] == "public" and not any(row[k] for k in ("starts", "ends", "url")))
    if row["date"]:
        check(date.fromisoformat(row["date"]).isoformat() == row["date"])
    for stamp in [row["starts"], row["ends"]]:
        if stamp:
            check(datetime.fromisoformat(stamp).tzinfo is not None, "生效时间必须包含时区")
    if row["ends"]:
        check(row["starts"] and datetime.fromisoformat(row["ends"]) > datetime.fromisoformat(row["starts"]),
              "结束时间必须晚于生效时间")
    if row["url"]:
        link = urlsplit(row["url"])
        check(link.scheme == "https" and link.netloc in STORES[row["platform"]]
              and link.path.startswith("/") and not link.query and not link.fragment
              and not re.search(r"[\s\\]", row["url"]), "只允许官方商店 HTTPS 链接，不能带查询参数或令牌")
    if row["stage"] == "published" and not draft:
        check(row["date"] and row["starts"] and row["url"], "发布需要已核实的日期、生效时间及商店入口")


def envelope(records):
    rows = [records[k] for k in sorted(records)]
    body = {"schema": SCHEMA, "records": rows, "revision": sum(1 + len(r["ancestors"]) for r in rows)}
    result = dict(body, digest=digest(body))
    check(len(canonical(result).encode()) <= MAX_BYTES, "清单超过大小限制")
    return result


def unpack(raw):
    check(len(raw) <= MAX_BYTES, "清单过大")
    def unique(pairs):
        obj = dict(pairs)
        check(len(obj) == len(pairs), "重复的清单字段")
        return obj
    try:
        doc = json.loads(raw, object_pairs_hook=unique)
        check(type(doc) is dict and type(doc.get("records")) is list and type(doc.get("revision")) is int)
        records = {}
        for row in doc["records"]:
            validate(row)
            check(key(row) not in records, "清单中有重复的发布记录")
            records[key(row)] = row
        check(records and doc == envelope(records), "清单摘要、格式或修订号不符")
        return records
    except (UnicodeError, RecursionError, TypeError, OverflowError, json.JSONDecodeError) as exc:
        raise ValueError("请上传有效的 UTF-8 发布清单") from exc


def merge(current, incoming):
    """Only accept direct descendants (including skipped revisions); absence never deletes."""
    merged = current.copy()
    changed = []
    for name, row in incoming.items():
        validate(row)
        prior = current.get(name)
        if row == prior:
            continue
        if prior:
            lineage = prior["ancestors"] + [digest(prior)]
            if row["ancestors"][:len(lineage)] != lineage or row["version"] != prior["version"]:
                raise Conflict("修订冲突，请核对维护站与本站版本 · " + name)
            if prior["date"] and row["date"] != prior["date"]:
                raise Conflict("修订不能更改原始发布日期 · " + name)
        if row["platform"] == "web":
            check(row == repository().get(name), "Web 记录必须与本站已部署的代码一致")
        merged[name] = row
        changed.append(name)
    builds = {}
    for r in merged.values():
        if r["platform"] != "web":
            ident = (r["platform"], r["app_id"], r["build"])
            check(builds.setdefault(ident, r["version"]) == r["version"], "同一构建不能使用不同版本名")
    envelope(merged)
    return merged, changed


def catalog(root, transaction=None):
    stored = root.release_catalog.find_one({"_id": "v1"}, session=transaction)
    records = repository()
    if stored:
        for row in stored["records"]:
            if row["platform"] != "web":
                records[key(row)] = row
    return records


def active(row, at):
    return (row["stage"] == "published" and datetime.fromisoformat(row["starts"]) <= at
            and (not row["ends"] or at < datetime.fromisoformat(row["ends"]))
            and date.fromisoformat(row["date"]) <= at.astimezone(datetime.fromisoformat(row["starts"]).tzinfo).date())


def visible(root, language, *, platform="harmony", app_id=BUNDLE, build=None, account=None, at=None):
    """Public callers omit account. A client marker is never proof of invitation."""
    at = at or datetime.now(timezone.utc)
    grants = {}
    if account:
        grants = {item["release"]:item.get("revision") for item in root.release_access.find({"account": account})}
    records = []
    for name, row in catalog(root).items():
        if row["platform"] != "web":
            if row["platform"] != platform or row["app_id"] != app_id:
                continue
            if row["channel"] == "invite" and grants.get(name) != digest(row):
                continue
            if row["stage"] != "history" and not active(row, at):
                continue
        records.append(row)
    # An installed build is one package even when it has passed through two channels.
    rank = lambda r: (r["stage"] == "published", r["channel"] == "public")
    chosen = {}
    for row in sorted(records, key=rank):
        chosen[(row["platform"], row["build"] or row["version"])] = row
    def order(row):
        version = tuple(map(int, row["version"].split()[0].split("."))) if row["platform"] == "web" else ()
        return row["date"], row["platform"] == "web", row["build"] or 0, version
    entries = []
    for row in sorted(chosen.values(), key=order, reverse=True):
        item = {k: row[k] for k in ("platform", "version", "channel", "build", "date", "app_id")}
        if row["stage"] == "history":
            item["channel"] = "history"
        item["notes"] = [{"text": n[language], **{k:n[k] for k in ("kind", "scope", "requires")}}
                         for n in row["notes"]]
        item["status"] = "history"
        if row["platform"] == "web":
            if row["version"] == VERSION_LABEL:
                item["status"] = "active"
        elif build == row["build"]:
            item["status"] = "installed"
        elif row["stage"] == "published":
            item["status"] = "available"
        entries.append(item)
    eligible = [r for r in chosen.values() if r["platform"] != "web" and r["stage"] == "published"]
    latest = max(eligible, key=lambda r: r["build"], default=None)
    update = {"status": "unknown"}
    if build and latest:
        if build < latest["build"]:
            update = {**{k: latest[k] for k in ("version", "build", "url", "channel")}, "status": "update"}
        elif build == latest["build"]:
            update["status"] = "current"
    return dict(web_version=VERSION_LABEL, releases=entries, update=update)


def revise(original, submitted):
    row = deepcopy(submitted)
    row["ancestors"] = original["ancestors"] + [digest(original)] if original else []
    if original and {**row, "ancestors": original["ancestors"]} == original:
        return original
    return row
