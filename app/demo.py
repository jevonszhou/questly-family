"""Create synthetic families on a local development instance."""

import click
from flask import current_app
from flask.cli import with_appcontext
from werkzeug.security import generate_password_hash

from .db import family_db, registry
from .families import create_family
from .models import create_kid, now

DEMO_FAMILIES = (
    ("demo-bamboo", "竹子之家", "小竹", "🐼", "9011", "8011", "阅读 15 分钟", "周末选一本书"),
    ("demo-stars", "星星之家", "小星", "🦊", "9022", "8022", "整理书桌", "选择周末电影"),
)


@click.command("seed-demo")
@click.password_option(confirmation_prompt=True, help="Password for both local demonstration parents.")
@with_appcontext
def seed_demo(password):
    """Create two independent families, each with a child, task and reward."""
    if current_app.config["PUBLIC_ORIGIN"]:
        raise click.ClickException("Use the demo command only on a local instance.")
    if len(password) < 12:
        raise click.ClickException("Use a demo password of at least 12 characters.")
    root = registry()
    for login, family, child, avatar, parent_pin, pin, quest, reward in DEMO_FAMILIES:
        if root.accounts.find_one({"username": login}):
            click.echo(f"{login}: already initialized")
            continue
        account_id = root.accounts.insert_one({
            "username": login, "password_hash": generate_password_hash(password), "created_at": now(),
        }).inserted_id
        family_id = None
        try:
            family_id = create_family(account_id, family, "Asia/Shanghai", f"{family}家长", parent_pin)
            db = family_db(family_id)
            create_kid(db, child, avatar, None, pin=pin, points=10)
            db.quests.insert_one({
                "title": quest, "emoji": "⭐", "points": 5, "repeat": "daily", "times_per_period": 1,
                "description": "", "subtasks": [], "assigned_to": [], "active": True,
            })
            db.rewards.insert_one({"title": reward, "emoji": "🎁", "cost": 15, "active": True})
        except Exception:
            if family_id:
                root.memberships.delete_one({"family_id": family_id, "account_id": account_id})
                root.families.delete_one({"_id": family_id})
                root.client.drop_database(family_db(family_id).name)
            root.accounts.delete_one({"_id": account_id})
            raise
        click.echo(f"{login}: {family} · 家长 PIN {parent_pin} · {child} · 儿童 PIN {pin}")
