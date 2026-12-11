"""Notifications.

Everything worth telling someone about is recorded in-app first — that always
works, needs no setup, and no permissions. On top of that, each person can
have any number of delivery channels (ntfy on a tablet, Signal for a parent),
so a young child gets in-app only while an older one gets a push.

Outbound sends happen on a small background pool: a slow or dead endpoint must
never hold up the request that triggered it. Nothing here touches the Flask
app context, so it is safe off-thread — callers pass in plain data.
"""

import http.client
import ipaddress
import json
import logging
import os
import re
import socket
import urllib.error
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone

from .version import __version__

log = logging.getLogger(__name__)

_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="questly-notify")
# signal-cli in "normal" mode starts a JVM per request; a cold first call can
# take well over ten seconds.
TIMEOUT = int(os.environ.get("NOTIFY_TIMEOUT", "30"))


# ---------------------------------------------------------------------------
# what can happen
# ---------------------------------------------------------------------------

EVENTS = {
    # for children
    "shop_new":          {"who": "kid",    "label": "Something new in the shop", "icon": "\U0001f6cd️"},
    "points_awarded":    {"who": "kid",    "label": "I get points",              "icon": "⭐"},
    "purchase_approved": {"who": "kid",    "label": "My reward is ready",        "icon": "\U0001f389"},
    "purchase_rejected": {"who": "kid",    "label": "A purchase was turned down","icon": "↩️"},
    "quest_approved":    {"who": "kid",    "label": "A quest was approved",      "icon": "✅"},
    "quest_rejected":    {"who": "kid",    "label": "A quest was sent back",     "icon": "\U0001f504"},
    "goal_reached":      {"who": "kid",    "label": "I can afford what I'm saving for", "icon": "\U0001f3af"},
    # for grown-ups
    "approval_waiting":  {"who": "parent", "label": "Something needs approving", "icon": "⏳"},
}


def events_for(role):
    return {k: v for k, v in EVENTS.items() if v["who"] == role}


# ---------------------------------------------------------------------------
# where it can go
# ---------------------------------------------------------------------------

USER_AGENT = f"Questly/{__version__} (+https://github.com/mahansford/questly)"


def _is_public(address):
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


def _notification_url(url):
    parts = urllib.parse.urlsplit(url)
    if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None
            or parts.fragment or re.search(r"[\s\\%]", parts.netloc)
            or (parts.port is not None and not parts.port)):
        raise ValueError("Invalid notification endpoint")
    origin = f"{parts.scheme}://{parts.netloc.lower()}"
    private_allowed = origin in os.environ.get("NOTIFY_ALLOWED_PRIVATE_ORIGINS", "").lower().split()
    if not private_allowed:
        try:
            literal = ipaddress.ip_address(parts.hostname)
        except ValueError:
            literal = None
        if (literal and not _is_public(literal)) or parts.hostname.rstrip(".").lower() == "localhost":
            raise ValueError("Private notification endpoint is not configured")
    return parts, private_allowed


@contextmanager
def _request(url, method, body=None, headers=None):
    parts, private_allowed = _notification_url(url)
    port = parts.port or (443 if parts.scheme == "https" else 80)
    resolved = socket.getaddrinfo(parts.hostname, port, type=socket.SOCK_STREAM)
    address = next((item[4][0] for item in resolved if private_allowed or _is_public(item[4][0])), None)
    if address is None:
        raise ValueError("Private notification endpoint is not configured")
    connection_type = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    connection = connection_type(parts.hostname, port, timeout=TIMEOUT)
    # Connect to the checked address without resolving again. TLS still uses the original hostname.
    connection._create_connection = lambda _, timeout, source: socket.create_connection(
        (address, port), timeout, source)
    target = urllib.parse.urlunsplit(("", "", parts.path or "/", parts.query, ""))
    try:
        connection.request(method, target, body=body, headers={"User-Agent": USER_AGENT, **(headers or {})})
        with connection.getresponse() as response:
            if not 200 <= response.status < 300:
                raise urllib.error.HTTPError(url, response.status, response.reason, response.headers, None)
            yield response
    finally:
        connection.close()


def _post(url, data, headers=None, method="POST"):
    body = data if isinstance(data, bytes) else json.dumps(data).encode()
    sent = {"Content-Type": "application/json"}
    sent.update(headers or {})
    with _request(url, method, body, sent) as r:
        return r.status


def _send_ntfy(cfg, title, body):
    server = (cfg.get("server") or "https://ntfy.sh").rstrip("/")
    headers = {"Title": title.encode("utf-8").decode("latin-1", "ignore"),
               "Content-Type": "text/plain; charset=utf-8"}
    if cfg.get("token"):
        headers["Authorization"] = f"Bearer {cfg['token']}"
    return _post(f"{server}/{cfg['topic']}", body.encode("utf-8"), headers)


def _send_signal(cfg, title, body):
    """Signal has no public API; this talks to a self-hosted
    signal-cli-rest-api. Recipients may be phone numbers or `group.<id>`."""
    api = (cfg.get("api_url") or "").rstrip("/")
    recipients = [r.strip() for r in (cfg.get("recipients") or "").split(",") if r.strip()]
    return _post(f"{api}/v2/send", {
        # Signal's own emphasis syntax; the bridge renders it when styled.
        "message": f"*{title}*\n{body}",
        "number": cfg.get("number"),
        "recipients": recipients,
        "text_mode": "styled",
    })


def signal_groups(api_url, number):
    """Ask the bridge which groups this number is in, so a grown-up can pick
    one instead of hunting for a base64 group id. Returns (groups, error)."""
    api = (api_url or "").rstrip("/")
    if not api or not number:
        return [], "Fill in the bridge URL and your Signal number first."
    url = f"{api}/v1/groups/{urllib.parse.quote(number, safe='')}"
    try:
        with _request(url, "GET") as r:
            data = json.loads(r.read(262144) or b"[]")
    except urllib.error.HTTPError as exc:
        return [], f"The bridge said HTTP {exc.code}. Is that number registered?"
    except (OSError, ValueError, http.client.HTTPException):
        return [], "无法连接 Signal Bridge 或读取群组。"

    if isinstance(data, dict):                # some builds wrap the list
        data = data.get("groups", [])
    if not isinstance(data, list):
        return [], "Signal Bridge 返回了无法识别的群组列表。"

    groups = []
    for g in data:
        if not isinstance(g, dict):
            continue
        gid = g.get("id") or g.get("internal_id")
        if isinstance(gid, str) and gid:
            groups.append({"id": gid, "name": str(g.get("name") or "(unnamed group)")})

    if groups:
        return sorted(groups, key=lambda g: g["name"].lower()), None
    return [], _no_groups_hint(api, len(data))


def _no_groups_hint(api, raw_count):
    """An empty group list is nearly always a sync problem rather than a real
    absence of groups, so say which, and what to do about it."""
    if raw_count:
        return (f"The bridge returned {raw_count} group(s) but none had an id "
                "Questly could use — check the bridge version.")

    mode = None
    try:
        with _request(f"{api}/v1/about", "GET") as r:
            mode = (json.loads(r.read(262144) or b"{}") or {}).get("mode")
    except Exception:                                       # noqa: BLE001
        pass

    if mode in ("normal", "native"):
        return (f"No groups yet. In {mode} mode the bridge only learns about "
                "groups when something calls receive — nothing has yet. Call "
                "/v1/receive/<your number> once, or set MODE=json-rpc on the "
                "bridge so it stays synced.")
    return ("No groups found. If you've only just linked this number, the "
            "bridge may not have synced yet — try again shortly.")


def _send_gotify(cfg, title, body):
    server = (cfg.get("server") or "").rstrip("/")
    query = urllib.parse.urlencode({"token": cfg.get("token")})
    return _post(f"{server}/message?{query}",
                 {"title": title, "message": body, "priority": 5})


def _send_telegram(cfg, title, body):
    return _post(f"https://api.telegram.org/bot{cfg.get('token')}/sendMessage",
                 {"chat_id": cfg.get("chat_id"), "text": f"{title}\n{body}"})


def _send_discord(cfg, title, body):
    return _post(cfg.get("webhook_url"), {"content": f"**{title}**\n{body}"})


def _send_pushover(cfg, title, body):
    payload = urllib.parse.urlencode({
        "token": cfg.get("token"), "user": cfg.get("user_key"),
        "title": title, "message": body}).encode()
    return _post("https://api.pushover.net/1/messages.json", payload,
                 {"Content-Type": "application/x-www-form-urlencoded"})


def _send_webhook(cfg, title, body):
    return _post(cfg.get("url"), {"title": title, "body": body})


CHANNELS = {
    "ntfy": {
        "label": "ntfy", "icon": "\U0001f4f2", "send": _send_ntfy,
        "blurb": "Free push to the ntfy app on a phone or tablet. Good for kids — "
                 "they just subscribe to a topic, no account needed.",
        "fields": [
            ("topic",  "Topic",  "text", True,  "questly-ava-8f3k", "Make it hard to guess: anyone who knows it can read the messages."),
            ("server", "Server", "text", False, "https://ntfy.sh", "Leave blank for the public ntfy.sh, or point at your own."),
            ("token",  "Access token", "password", False, "", "Only if your server requires auth."),
        ],
    },
    "signal": {
        "label": "Signal", "icon": "\U0001f512", "send": _send_signal,
        "blurb": "Signal has no public API, so this posts to a self-hosted "
                 "signal-cli-rest-api bridge (available in Unraid Community Apps).",
        "fields": [
            ("api_url",    "Bridge URL", "text", True, "http://192.168.1.50:8080", "Where signal-cli-rest-api is listening."),
            ("number",     "Send from",  "text", True, "+447700900000", "The registered Signal number, in international format."),
            ("recipients", "Send to",    "text", True, "+447700900001", "Phone numbers and/or group ids, comma-separated. Use Find my groups to pick one."),
        ],
    },
    "gotify": {
        "label": "Gotify", "icon": "\U0001f4ec", "send": _send_gotify,
        "blurb": "Self-hosted push server with Android and web clients.",
        "fields": [
            ("server", "Server URL",  "text", True, "http://192.168.1.50:8080", ""),
            ("token",  "App token",   "password", True, "", "From Gotify's Apps page."),
        ],
    },
    "telegram": {
        "label": "Telegram", "icon": "✈️", "send": _send_telegram,
        "blurb": "Messages from a bot you create with @BotFather.",
        "fields": [
            ("token",   "Bot token", "password", True, "", "From @BotFather."),
            ("chat_id", "Chat ID",   "text",     True, "", "Your own chat, or a group's id."),
        ],
    },
    "discord": {
        "label": "Discord", "icon": "\U0001f4ac", "send": _send_discord,
        "blurb": "Posts into a Discord channel via a webhook. Slack-style "
                 "webhooks work too if they accept a `content` field.",
        "fields": [
            ("webhook_url", "Webhook URL", "password", True, "", "Channel settings \u2192 Integrations \u2192 Webhooks. Treat it as a secret: anyone with it can post."),
        ],
    },
    "pushover": {
        "label": "Pushover", "icon": "\U0001f514", "send": _send_pushover,
        "blurb": "Paid one-off app for iOS and Android.",
        "fields": [
            ("token",    "API token", "password", True, "", "From your Pushover application."),
            ("user_key", "User key",  "password", True, "", "From your Pushover dashboard."),
        ],
    },
    "webhook": {
        "label": "Webhook", "icon": "\U0001f517", "send": _send_webhook,
        "blurb": "Posts {\"title\", \"body\"} as JSON anywhere you like — "
                 "Home Assistant, Node-RED, your own script.",
        "fields": [
            ("url", "URL", "text", True, "http://192.168.1.50:1880/questly", ""),
        ],
    },
}


def valid_parent_channel(kind, config):
    if kind not in CHANNELS or any(
        required and not config.get(key) for key, _, _, required, _, _ in CHANNELS[kind]["fields"]
    ):
        return False
    urls = {"ntfy": "server", "signal": "api_url", "gotify": "server", "discord": "webhook_url", "webhook": "url"}
    endpoint = config.get(urls.get(kind))
    if endpoint:
        try:
            parts, _ = _notification_url(endpoint)
        except ValueError:
            return False
        if parts.query and kind in ("ntfy", "signal", "gotify"):
            return False
    if kind == "ntfy":
        return bool(re.fullmatch(r"[A-Za-z0-9_-]{1,64}", config.get("topic", "")))
    if kind == "telegram":
        return bool(re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", config.get("token", "")))
    return True


def channel_summary(channel):
    """One-line description for the settings list, never showing a secret."""
    spec = CHANNELS.get(channel.get("type"))
    if not spec:
        return channel.get("type", "unknown")
    cfg = channel.get("config", {})
    for key in ("topic", "recipients", "chat_id"):
        if cfg.get(key):
            return f"{spec['label']} → {cfg[key]}"
    return spec["label"]


# ---------------------------------------------------------------------------
# sending
# ---------------------------------------------------------------------------

def deliver(channel, title, body):
    """Push to one channel. Returns (ok, message). Safe to call off-thread."""
    spec = CHANNELS.get(channel.get("type"))
    if not spec:
        return False, f"Unknown channel type {channel.get('type')!r}"
    try:
        status = spec["send"](channel.get("config", {}), title, body)
        return True, f"HTTP {status}"
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code} from the service"
    except (OSError, ValueError, http.client.HTTPException):
        return False, "无法连接通知服务，请检查渠道配置。"


def _deliver_quietly(channel, title, body):
    ok, detail = deliver(channel, title, body)
    if not ok:
        log.warning("notification via %s failed: %s", channel.get("type"), detail)


def compose(*lines):
    """Join the non-empty lines of a message body.

    Kept deliberately plain: ntfy, Gotify and Telegram show it as-is, while
    Signal and Discord add their own emphasis to the title around it.
    """
    return "\n".join(str(l) for l in lines if l)


def notify(db, user, event, title, body, url=None):
    """Record a notification for a user document or ID within the current family."""
    if event not in EVENTS:
        raise ValueError(f"unknown event {event!r}")

    if not isinstance(user, dict):
        user = db.users.find_one({"_id": user})
    if not user:
        return None

    doc = {
        "user_id": user["_id"],
        "event": event,
        "title": title,
        "body": body,
        "url": url,
        "read": False,
        "created_at": datetime.now(timezone.utc),
    }
    db.notifications.insert_one(doc)
    if user.get("role") == "parent" and user.get("status") != "inactive":
        for channel in user.get("channels", []):
            if (channel.get("enabled", True) and (not channel.get("events") or event in channel["events"])
                    and valid_parent_channel(channel.get("type"), channel.get("config", {}))):
                _pool.submit(_deliver_quietly, channel, title, body)

    return doc


def fanout(db, user, event, title, body):
    # Cloud tenants can keep private in-app notices.
    return None


def notify_many(db, users, event, title, body, url=None):
    for user in users:
        notify(db, user, event, title, body, url)


# ---------------------------------------------------------------------------
# reading
# ---------------------------------------------------------------------------

def unread_count(db, user_id):
    return db.notifications.count_documents({"user_id": user_id, "read": False})


def recent(db, user_id, limit=50):
    return list(db.notifications.find({"user_id": user_id})
                .sort("created_at", -1).limit(limit))


def mark_all_read(db, user_id):
    db.notifications.update_many({"user_id": user_id, "read": False},
                                 {"$set": {"read": True}})
