"""A compact receipt is committed alongside each native business operation."""
from datetime import datetime, timezone
from hashlib import sha256
import json

from pymongo.errors import DuplicateKeyError


class Conflict(Exception):
    pass


def command_id(member_id, key):
    return sha256(f"{member_id}:{key}".encode()).hexdigest()


def execute(db, actor, key, path, data, apply):
    """The family database and member scope the key across all devices and routes."""
    ident = command_id(actor["_id"], key)
    signature = sha256(json.dumps([path, data], sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    def commit(tx):
        previous = db.api_commands.find_one({"_id": ident}, session=tx)
        if previous:
            if previous["signature"] != signature:
                raise Conflict("请求编号已用于其他操作。")
            return previous["receipt"], True
        receipt = apply(tx, "api:" + ident)
        db.api_commands.insert_one({"_id": ident, "signature": signature, "receipt": receipt,
                                    "created_at": datetime.now(timezone.utc)}, session=tx)
        return receipt, False

    for _ in range(3):
        try:
            with db.client.start_session() as tx:
                return tx.with_transaction(commit)
        except DuplicateKeyError:
            # Re-read the receipt after a concurrent first insert, e.g. the first step.
            continue
    raise Conflict("记录已变化，请重新核对。")
