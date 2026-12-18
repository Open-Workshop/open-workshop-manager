"""Integration test for the legacy-to-game tag migration on an empty MySQL database.

Set OW_GAME_TAG_MIGRATION_TEST_URL to a mysql+aiomysql URL whose database is
exactly ow_game_tags_migration_test. The database must already exist and be empty.
"""

from __future__ import annotations

import os
import runpy
import unittest
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

URL = os.environ.get("OW_GAME_TAG_MIGRATION_TEST_URL")
MIGRATION = (
    Path(__file__).resolve().parents[1] / "migration_scripts" / "isolate_game_tags.py"
)


@unittest.skipUnless(URL, "OW_GAME_TAG_MIGRATION_TEST_URL is not set")
class GameTagMigrationMySQLTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        url = make_url(URL)
        if (
            url.drivername != "mysql+aiomysql"
            or url.database != "ow_game_tags_migration_test"
        ):
            self.fail("The integration test requires its dedicated empty database")
        self.engine = create_async_engine(URL)
        async with self.engine.begin() as conn:
            count = await conn.scalar(
                text(
                    "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema=DATABASE()"
                )
            )
            if count:
                self.fail("The dedicated test database must be empty")
            statements = (
                "CREATE TABLE games (id INT PRIMARY KEY) ENGINE=InnoDB",
                "CREATE TABLE mods (id INT PRIMARY KEY, game INT) ENGINE=InnoDB",
                "CREATE TABLE modpacks (id INT PRIMARY KEY, game INT) ENGINE=InnoDB",
                "CREATE TABLE tag_groups (id INT PRIMARY KEY AUTO_INCREMENT, name VARCHAR(128) NOT NULL) ENGINE=InnoDB",
                "CREATE TABLE tags (id INT PRIMARY KEY AUTO_INCREMENT, name VARCHAR(128), group_id INT, CONSTRAINT fk_tags_group_id FOREIGN KEY (group_id) REFERENCES tag_groups(id)) ENGINE=InnoDB",
                "CREATE TABLE unity_allowed_mods_tags (game_id INT, tag_id INT, FOREIGN KEY (tag_id) REFERENCES tags(id)) ENGINE=InnoDB",
                "CREATE TABLE unity_mods_tags (mod_id INT, tag_id INT, KEY mod_id(mod_id), KEY tag_id(tag_id), CONSTRAINT unity_mods_tags_ibfk_1 FOREIGN KEY (mod_id) REFERENCES mods(id), CONSTRAINT unity_mods_tags_ibfk_2 FOREIGN KEY (tag_id) REFERENCES tags(id)) ENGINE=InnoDB",
                "CREATE TABLE modpacks_tags (modpack_id INT NOT NULL, tag_id INT NOT NULL, UNIQUE KEY ux_modpacks_tags_modpack_tag (modpack_id,tag_id), KEY ix_modpacks_tags_tag_modpack(tag_id,modpack_id), CONSTRAINT fk_modpacks_tags_modpack_id FOREIGN KEY (modpack_id) REFERENCES modpacks(id) ON DELETE CASCADE, CONSTRAINT fk_modpacks_tags_tag_id FOREIGN KEY (tag_id) REFERENCES tags(id) ON DELETE CASCADE) ENGINE=InnoDB",
                "INSERT INTO games VALUES (1),(2)",
                "INSERT INTO mods VALUES (10,1),(20,2)",
                "INSERT INTO modpacks VALUES (30,2)",
                "INSERT INTO tag_groups VALUES (1,'shared group')",
                "INSERT INTO tags VALUES (1,'shared',1),(2,'local',1)",
                "INSERT INTO unity_allowed_mods_tags VALUES (1,1),(2,1),(2,2)",
                "INSERT INTO unity_mods_tags VALUES (10,1),(20,1),(20,2)",
                "INSERT INTO modpacks_tags VALUES (30,1)",
            )
            for statement in statements:
                await conn.execute(text(statement))

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def test_preserves_links_and_enforces_game_boundaries(self):
        run = runpy.run_path(str(MIGRATION))["run"]
        with patch.dict(os.environ, {"OW_TAG_MIGRATION_DATABASE_URL": URL}):
            async with self.engine.begin() as conn:
                await conn.execute(text("INSERT INTO unity_mods_tags VALUES (10,1)"))
            with self.assertRaisesRegex(RuntimeError, "duplicate mod-tag pairs"):
                await run(True)
            async with self.engine.begin() as conn:
                columns = await conn.scalar(
                    text(
                        """SELECT COUNT(*) FROM information_schema.columns
                    WHERE table_schema=DATABASE() AND table_name='tags' AND column_name='game_id'"""
                    )
                )
                self.assertEqual(columns, 0)
                await conn.execute(
                    text(
                        "DELETE FROM unity_mods_tags WHERE mod_id=10 AND tag_id=1 LIMIT 1"
                    )
                )
            await run(False)
            await run(True)
        async with self.engine.connect() as conn:
            self.assertEqual(
                await conn.scalar(text("SELECT COUNT(*) FROM unity_mods_tags")), 3
            )
            self.assertEqual(
                await conn.scalar(text("SELECT COUNT(*) FROM modpacks_tags")), 1
            )
            self.assertEqual(
                await conn.scalar(
                    text("SELECT COUNT(*) FROM tags WHERE name='shared'")
                ),
                2,
            )
            self.assertEqual(
                await conn.scalar(
                    text(
                        "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema=DATABASE() AND table_name='unity_allowed_mods_tags'"
                    )
                ),
                0,
            )
            other_tag = await conn.scalar(
                text("SELECT id FROM tags WHERE name='shared' AND game_id=2")
            )
            with self.assertRaises(IntegrityError):
                await conn.execute(
                    text("INSERT INTO unity_mods_tags VALUES (10,:tag,1)"),
                    {"tag": other_tag},
                )
            await conn.rollback()
            with self.assertRaises(IntegrityError):
                await conn.execute(text("INSERT INTO modpacks_tags VALUES (30,1,2)"))
            await conn.rollback()
            with self.assertRaises(IntegrityError):
                await conn.execute(
                    text(
                        "INSERT INTO tags(name,game_id,group_id) SELECT 'bad', 1, id FROM tag_groups WHERE game_id=2 LIMIT 1"
                    )
                )
            await conn.rollback()


if __name__ == "__main__":
    unittest.main()
