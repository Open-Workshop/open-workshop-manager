"""Migrate legacy flags on an explicitly disposable, local MySQL database."""

import os
import unittest
from pathlib import Path

from sqlalchemy import inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from open_workshop_manager.permissions import parse_rules

MYSQL_URL = os.environ.get("OW_PERMISSIONS_TEST_MYSQL_URL")
LEGACY = {
    "write_comments": ("comment:write", 1),
    "set_reactions": ("reaction:set", 1),
    "create_reactions": ("reaction:create", 0),
    "mute_users": ("user:mute:any", 0),
    "publish_games": ("game:create", 0),
    "change_self_games": ("game:edit:author", 1),
    "change_games": ("game:edit:any", 0),
    "change_authorship_games": ("game:authors:any", 0),
    "delete_games": ("game:delete:any", 0),
    "publish_mods": ("mod:create", 1),
    "change_authorship_mods": ("mod:authors:any", 0),
    "change_self_mods": ("mod:edit:author", 1),
    "change_mods": ("mod:edit:any", 0),
    "delete_self_mods": ("mod:delete:owner", 1),
    "delete_mods": ("mod:delete:any", 0),
    "publish_modpacks": ("modpack:create", 1),
    "change_authorship_modpacks": ("modpack:authors:any", 0),
    "change_self_modpacks": ("modpack:edit:author", 1),
    "change_modpacks": ("modpack:edit:any", 0),
    "delete_self_modpacks": ("modpack:delete:owner", 1),
    "delete_modpacks": ("modpack:delete:any", 0),
    "create_forums": ("forum:create", 1),
    "change_authorship_forums": ("forum:authors:any", 0),
    "change_self_forums": ("forum:edit:author", 1),
    "change_forums": ("forum:edit:any", 0),
    "delete_self_forums": ("forum:delete:owner", 1),
    "delete_forums": ("forum:delete:any", 0),
    "change_username": ("profile:nickname:own", 1),
    "change_about": ("profile:about:own", 1),
    "change_avatar": ("profile:avatar:own", 1),
    "vote_for_reputation": ("reputation:vote", 1),
}


@unittest.skipUnless(MYSQL_URL, "requires an empty local ow_test_ MySQL database")
class NamedPermissionsMySQLTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        url = make_url(MYSQL_URL)
        if (
            url.drivername != "mysql+aiomysql"
            or url.host not in {"localhost", "127.0.0.1", "::1"}
            or not (url.database or "").startswith("ow_test_")
        ):
            self.fail("test requires a local, explicitly named ow_test_ database")
        self.engine = create_async_engine(url)
        async with self.engine.begin() as conn:
            if await conn.run_sync(lambda c: inspect(c).get_table_names()):
                self.fail("test database must be empty")
            columns = ", ".join(
                f"`{name}` TINYINT NULL DEFAULT {default}"
                for name, (_, default) in LEGACY.items()
            )
            await conn.execute(
                text(
                    f"CREATE TABLE accounts (id INT PRIMARY KEY, admin TINYINT NOT NULL DEFAULT 0, {columns})"
                )
            )
            await conn.execute(
                text("INSERT INTO accounts (id, admin) VALUES (1, 0), (2, 1)")
            )
            await conn.execute(
                text(
                    "UPDATE accounts SET publish_games=1, change_self_mods=0, change_mods=1, delete_self_mods=0, delete_mods=1, write_comments=NULL WHERE id=2"
                )
            )

    async def asyncTearDown(self):
        async with self.engine.begin() as conn:
            await conn.execute(text("DROP TABLE IF EXISTS game_mod_moderators"))
            await conn.execute(text("DROP TABLE IF EXISTS accounts"))
            await conn.execute(text("DROP TABLE IF EXISTS rights_sets"))
            await conn.execute(text("DROP TABLE IF EXISTS permission_definitions"))
        await self.engine.dispose()

    async def test_migration_preserves_each_flag_and_does_not_grant_game_creation(self):
        root = Path(__file__).resolve().parents[2] / "db/migrations"
        async with self.engine.begin() as conn:
            before = (
                (await conn.execute(text("SELECT * FROM accounts ORDER BY id")))
                .mappings()
                .all()
            )
            migration = (root / "20261214_named_permissions.sql").read_text(
                encoding="utf-8"
            )
            for statement in migration.split(";"):
                if statement.strip():
                    await conn.execute(text(statement))
            base = parse_rules(
                await conn.scalar(
                    text(
                        "SELECT permissions FROM rights_sets WHERE default_marker='default'"
                    )
                )
            )
            rows = (
                (
                    await conn.execute(
                        text(
                            "SELECT id, admin, rights_set_id, permissions_override FROM accounts ORDER BY id"
                        )
                    )
                )
                .mappings()
                .all()
            )
            for original, row in zip(before, rows):
                effective = dict(base)
                effective.update(parse_rules(row["permissions_override"]))
                self.assertEqual(row["admin"], original["admin"])
                self.assertIsNone(row["rights_set_id"])
                for legacy, (code, _) in LEGACY.items():
                    self.assertEqual(
                        effective[code], bool(original[legacy]), (row["id"], legacy)
                    )
            self.assertFalse(base["game:create"])
            self.assertTrue(parse_rules(rows[1]["permissions_override"])["game:create"])
            cleanup = (root / "20261214_drop_legacy_permission_flags.sql").read_text(
                encoding="utf-8"
            )
            for statement in cleanup.split(";"):
                if statement.strip():
                    await conn.execute(text(statement))
            remaining = await conn.run_sync(
                lambda c: {col["name"] for col in inspect(c).get_columns("accounts")}
            )
            self.assertFalse(remaining.intersection(LEGACY))
            self.assertTrue(
                {"id", "admin", "rights_set_id", "permissions_override"}.issubset(
                    remaining
                )
            )
