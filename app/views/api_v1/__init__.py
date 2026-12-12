"""JSON API. Browser cookies are accepted for reads only."""
from flask import Blueprint, g, jsonify, request
from werkzeug.exceptions import HTTPException

from .. import reports
from .common import require_member

bp = Blueprint("api_v1", __name__, url_prefix="/api/v1")


@bp.errorhandler(HTTPException)
def problem(error):
    messages = {400: "请求格式或筛选条件无效。", 401: "请登录并解锁成员。", 403: "无权执行该操作。",
                404: "找不到记录。", 409: "记录已变化，请刷新。", 413: "请求或结果过大。",
                415: "请使用 JSON。", 422: "请检查输入内容。", 429: "尝试次数过多，请稍后再试。"}
    message = messages.get(error.code, "请求未完成。")
    if error.description and not error.description.isascii():
        message = error.description
    return jsonify(error=message, status=error.code), error.code


@bp.before_request
def authenticate():
    from flask import abort
    from .devices import is_secure
    if request.endpoint == "api_v1.login":
        if not is_secure():
            abort(403, "设备登录需要 HTTPS。")
        return
    if request.method not in ("GET", "HEAD") or "Authorization" in request.headers:
        if not g.account_session or g.account_session.get("kind") != "device":
            abort(401)
        if request.endpoint != "api_v1.revoke" and not g.family_id:
            abort(403, "请在网页端检查家庭成员资格。")


@bp.get("/ledger")
@bp.get("/pet-events")
def records():
    require_member()
    own = g.user["_id"] if g.user["role"] == "kid" else None
    tab = "pets" if request.path.endswith("/pet-events") else "ledger"
    params = {**request.args.to_dict(), "tab": tab}
    data = reports._read(params, child_id=own)
    return jsonify(items=data["rows"], fields=data["available"], next_cursor=data["cursor"],
                   timezone=str(g.timezone))


from . import devices, reads, writes, exports  # noqa: E402,F401
