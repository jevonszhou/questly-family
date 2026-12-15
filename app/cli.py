"""Questly operator commands."""

import json
from collections import Counter
from datetime import timedelta

import click
from flask import current_app
from flask.cli import with_appcontext

from .demo import seed_demo
from . import billing, wechat_pay
from .db import family_db, registry
from .families import LIVE_MEMBERSHIP, OPEN_FAMILY
from .identities import _identity_key
from .models import now, oid
from .services.family_check import check_family
from .views.auth import normalize_phone


@click.command("account-upgrade")
@click.option("--apply", is_flag=True, help="Backfill stable identities and memberships after reviewing the report.")
@with_appcontext
def account_upgrade(apply):
    # Read through the raw client so a report never creates indexes or collections.
    root = current_app.extensions["mongo_client"][current_app.config["MONGO_DB"]]
    counts = Counter()
    phone_counts, email_counts = Counter(), Counter()
    for account in root.accounts.find({}, {"huawei_union_id": 1, "phone": 1, "email": 1}):
        counts["accounts"] += 1
        if account.get("phone"):
            canonical = normalize_phone(account["phone"])
            if canonical:
                phone_counts[canonical] += 1
            else:
                counts["unusable_phones"] += 1
        if account.get("email"):
            email_counts[account["email"].strip().lower()] += 1
        if account.get("huawei_union_id"):
            counts["huawei_accounts"] += 1
            key = _identity_key("huawei", "questly", "unionid", account["huawei_union_id"])
            if root.auth_identities.find_one({"_id": key, "account_id": {"$ne": account["_id"]}}):
                counts["huawei_conflicts"] += 1
    memberships = Counter(row["account_id"] for row in root.memberships.find(LIVE_MEMBERSHIP, {"account_id": 1}))
    counts["multiple_family_bindings"] = sum(count > 1 for count in memberships.values())
    counts["phone_collisions"] = sum(count > 1 for count in phone_counts.values())
    counts["email_collisions"] = sum(count > 1 for count in email_counts.values())
    for family in root.families.find({}, {"created_by_account_id": 1}):
        counts["families"] += 1
        counts["pin_only_parents"] += family_db(family["_id"]).users.count_documents(
            {"managed_parent": True, "status": {"$ne": "inactive"}})
        if not family.get("created_by_account_id") and not root.memberships.find_one(
            {"family_id": family["_id"], "role": "owner"}
        ):
            counts["families_without_creator"] += 1
    click.echo(json.dumps(dict(counts), sort_keys=True))
    if not apply:
        return
    if any(counts[k] for k in ("multiple_family_bindings", "phone_collisions", "email_collisions", "huawei_conflicts")):
        raise click.ClickException("Resolve the reported conflicts before backfilling.")
    root = registry()
    for account in root.accounts.find({}, {"huawei_union_id": 1, "phone": 1, "email": 1}):
        fields = {}
        if account.get("phone") and (phone := normalize_phone(account["phone"])) and phone != account["phone"]:
            fields["phone"] = phone
        if account.get("email") and (email := account["email"].strip().lower()) != account["email"]:
            fields["email"] = email
        if fields:
            root.accounts.update_one({"_id": account["_id"]}, {"$set": fields})
        if not account.get("huawei_union_id"):
            continue
        key = _identity_key("huawei", "questly", "unionid", account["huawei_union_id"])
        root.auth_identities.update_one({"_id": key, "account_id": account["_id"]}, {"$setOnInsert": {
            "provider": "huawei", "namespace": "questly", "subject_type": "unionid", "created_at": now(),
        }}, upsert=True)
    root.memberships.update_many({"status": {"$exists": False}}, {"$set": {"status": "active"}})
    for membership in root.memberships.find({"role": "owner"}).sort("_id", 1):
        root.families.update_one({"_id": membership["family_id"], "created_by_account_id": {"$exists": False}},
                                 {"$set": {"created_by_account_id": membership["account_id"]}})
    click.echo("Backfill complete.")


@click.command("payment-check")
@click.option("--expect", type=click.Choice(("off", "configured")))
@with_appcontext
def payment_check(expect):
    """Check WeChat Pay configuration locally without contacting the provider."""
    state = wechat_pay.check_configuration()
    click.echo(json.dumps({"wechat_pay": state}))
    if state in ("incomplete", "invalid") or (expect and state != expect):
        raise click.ClickException("Check WeChat Pay settings and mounted keys.")


@click.command("reconcile-payments")
@click.option("--limit", type=click.IntRange(1, 500), default=50)
@with_appcontext
def reconcile_payments(limit):
    channel = billing.gateway()
    if not channel.enabled():
        raise click.ClickException("WeChat Pay is not configured.")
    root = registry()
    cutoff = now() - timedelta(minutes=2)
    failed = 0
    pending = root.payment_orders.find({"status": "pending", "created_at": {"$lt": cutoff}})
    paid = root.payment_orders.find({"status": "paid", "paid_at": {"$gt": now() - timedelta(days=180), "$lt": cutoff},
                                    "refunded_at": {"$exists": False}, "$or": [
                                        {"last_reconciled_at": {"$exists": False}},
                                        {"last_reconciled_at": {"$lt": now() - timedelta(days=1)}},
                                    ]})
    orders = list(pending.sort("last_reconciled_at", 1).limit(limit))
    orders.extend(paid.sort("last_reconciled_at", 1).limit(max(1, limit - len(orders))))
    for order in orders:
        try:
            billing.sync_order(order)
            if root.payment_orders.find_one({"_id": order["_id"], "status": {"$in": ["closed", "paid"]}}):
                billing.review_transaction("order", order["_id"])
        except (OSError, ValueError, KeyError):
            failed += 1
            click.echo(f"Review order {order['_id']}", err=True)
            billing.review_transaction("order", order["_id"], "渠道查单失败或交易状态需要核对。")
        root.payment_orders.update_one({"_id": order["_id"]}, {"$set": {"last_reconciled_at": now()}})
    for refund in root.refunds.find({"status": "processing", "updated_at": {"$lt": cutoff}}).sort("last_reconciled_at", 1).limit(limit):
        order = root.payment_orders.find_one({"_id": refund["order_id"]})
        try:
            if not order:
                raise ValueError("Unknown order")
            if billing.sync_refund(order, refund) == "failed":
                failed += 1
                click.echo(f"Review refund {refund['_id']}", err=True)
        except (OSError, ValueError, KeyError):
            failed += 1
            click.echo(f"Review refund {refund['_id']}", err=True)
            billing.review_transaction("refund", refund["_id"], "退款结果需要核对。")
        root.refunds.update_one({"_id": refund["_id"]}, {"$set": {"last_reconciled_at": now()}})
    if failed:
        raise click.ClickException(f"{failed} transactions need review.")
    click.echo("Outstanding payments and refunds reconciled.")


@click.command("family-api-status")
@click.option("--expect", type=click.Choice(("off", "pilot", "on")), help="Fail if the effective scope differs.")
@with_appcontext
def family_api_status(expect):
    """Read the effective API scope and eligible family count without printing IDs."""
    config = current_app.config
    allowed = config["FAMILY_API_V1_FAMILIES"]
    mode = "off"
    if config["FAMILY_API_V1"]:
        mode = "pilot" if allowed is not None else "on"
    report = {"mode": mode, "routes": sum(r.endpoint.startswith("api_v1.") for r in current_app.url_map.iter_rules())}
    if allowed is not None:
        report["configured"] = len(allowed)
    if mode == "pilot":
        root = current_app.extensions["mongo_client"][config["MONGO_DB"]]
        report["eligible"] = root.families.count_documents({
            "_id": {"$in": [oid(value) for value in allowed]}, **OPEN_FAMILY,
        })
    click.echo(json.dumps(report, sort_keys=True))
    if allowed is not None and not allowed:
        raise click.ClickException("Invalid API family list. Access is disabled.")
    if expect and mode != expect:
        raise click.ClickException("Unexpected family API scope.")
    if mode == "pilot" and report["eligible"] != len(allowed):
        raise click.ClickException("Some pilot families are unavailable.")


@click.command("family-check")
@click.option("--family-id", help="Limit the read-only integrity report to one family.")
@with_appcontext
def family_check(family_id):
    root = current_app.extensions["mongo_client"][current_app.config["MONGO_DB"]]
    selected = oid(family_id)
    if family_id and not selected:
        raise click.ClickException("Invalid family ID.")
    query = {"_id": selected} if selected else {}
    families = list(root.families.find(query, {"_id": 1}))
    if selected and not families:
        raise click.ClickException("Family not found.")
    for item in families:
        family = item["_id"]
        click.echo(json.dumps({"family_id": str(family), **check_family(family_db(family))}, sort_keys=True))


def register(app):
    app.cli.add_command(seed_demo)
    app.cli.add_command(family_check)
    app.cli.add_command(family_api_status)
    app.cli.add_command(account_upgrade)
    app.cli.add_command(reconcile_payments)
    app.cli.add_command(payment_check)
