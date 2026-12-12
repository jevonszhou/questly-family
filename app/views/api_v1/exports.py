"""An export is authorized on every attempt. Store only an audit row and a digest."""
import hmac
from hashlib import sha256

from flask import abort, current_app, g, request
from werkzeug.datastructures import MultiDict

from ...db import get_db
from ...services.commands import command_id
from .. import reports
from . import bp
from .common import payload, require_member
from .writes import request_key, run


@bp.post("/parent/exports")
def export():
    require_member("parent")
    if not reports.may_export():
        abort(403)
    data = payload("format", "tab", "privacy", "cols", "kid_id", "start", "end", "filter", "record", "transaction")
    for key, value in data.items():
        if key == "cols":
            if not isinstance(value, list) or not 1 <= len(value) <= 40 or any(
                    not isinstance(col, str) or len(col) > 64 for col in value):
                abort(422)
        elif not isinstance(value, str) or len(value) > 64:
            abort(422)
    ident = command_id(g.user["_id"], request_key())
    salt = hmac.digest(current_app.secret_key.encode(), ("export:" + ident).encode(), "sha256")
    result, audit = reports.prepare_export(MultiDict(data), salt=salt)
    checksum = sha256(result.get_data()).hexdigest()

    def apply(tx, key):
        record = get_db().audit_logs.insert_one(audit, session=tx)
        return {"_id": record.inserted_id, "checksum": checksum}

    receipt, replay = run(data, apply)
    if receipt["checksum"] != checksum:
        abort(409, "记录已更新，请使用新的请求编号重新导出。")
    result.headers["X-Export-Id"] = str(receipt["_id"])
    result.headers["Idempotency-Replayed"] = "true" if replay else "false"
    return result
