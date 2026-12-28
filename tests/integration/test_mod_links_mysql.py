"""MySQL coverage for unique directed mod relations and the one-time migration."""

import asyncio
import datetime
import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy import inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from open_workshop_manager import standarts
from open_workshop_manager.api_models import ModDependencyUpsert
from open_workshop_manager.association import api_association_control as links
from open_workshop_manager.mods import api_mod
from open_workshop_manager.sql_logic import sql_catalog as catalog

URL = os.environ.get("OW_TRANSACTION_TEST_MYSQL_URL")
SQL = (
    Path(__file__).resolve().parents[2] / "db/migrations/20261228_unique_mod_links.sql"
)


@unittest.skipUnless(URL, "requires the isolated MySQL transaction database")
class ModLinksMySQLTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        url = make_url(URL)
        if (
            url.drivername != "mysql+aiomysql"
            or url.host not in {"localhost", "127.0.0.1"}
            or url.database != "ow_test_txn_atomicity"
        ):
            self.fail("requires the local isolated ow_test_txn_atomicity database")
        self.engine = create_async_engine(url)
        self.addAsyncCleanup(self.engine.dispose)
        self.tables = [
            catalog.Game.__table__,
            catalog.Mod.__table__,
            catalog.mods_dependencies,
            catalog.mods_conflicts,
        ]
        async with self.engine.begin() as conn:
            if await conn.run_sync(lambda c: inspect(c).get_table_names()):
                self.fail("test database must be empty")
            self.addAsyncCleanup(self.drop_tables)
            await conn.run_sync(
                lambda c: catalog.Base.metadata.create_all(c, tables=self.tables)
            )
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.sessions.begin() as session:
            session.add(
                catalog.Game(
                    id=1,
                    name="game",
                    type="game",
                    source="local",
                    mods_downloads=0,
                    mods_count=0,
                )
            )
            await session.flush()
            for i in (1, 2, 3):
                session.add(
                    catalog.Mod(
                        id=i,
                        name=f"mod {i}",
                        size_direct=0,
                        size_torrent=0,
                        rating=0,
                        condition=0,
                        public=0,
                        source="local",
                        downloads=0,
                        adult=False,
                        game=1,
                        date_creation=datetime.datetime(2020, 1, 1),
                    )
                )
        self.post = SimpleNamespace(method="POST", url="http://local.test/")
        self.put = SimpleNamespace(method="PUT", url="http://local.test/")

    async def drop_tables(self):
        async with self.engine.begin() as conn:
            await conn.run_sync(
                lambda c: catalog.Base.metadata.drop_all(c, tables=self.tables)
            )

    async def make_old_schema(self):
        async with self.engine.begin() as conn:
            for table, field in (
                ("dependencies", "dependence"),
                ("conflicts", "conflict"),
            ):
                index = f"ix_unity_mods_{table}_mod_{field}"
                await conn.execute(
                    text(
                        f"ALTER TABLE unity_mods_{table} DROP INDEX {index}, "
                        f"ADD INDEX {index} (mod_id,{field})"
                    )
                )
            await conn.execute(
                text(
                    "ALTER TABLE unity_mods_dependencies "
                    "MODIFY mod_id INT NULL, MODIFY dependence INT NULL"
                )
            )
            await conn.execute(
                text(
                    "INSERT INTO unity_mods_dependencies VALUES "
                    "(1,2,1),(1,2,1),(1,2,1),(2,1,0),(1,3,0)"
                )
            )
            await conn.execute(
                text("INSERT INTO unity_mods_conflicts VALUES (1,2),(1,2),(2,1)")
            )

    async def migrate(self):
        sql = "\n".join(
            line for line in SQL.read_text().splitlines() if not line.startswith("--")
        )
        async with self.engine.connect() as conn:
            try:
                for stmt in sql.split(";"):
                    if stmt.strip():
                        await conn.exec_driver_sql(stmt)
            finally:
                # Close the physical connection, including table locks on a failed preflight.
                await conn.invalidate()

    async def rows(self):
        async with self.engine.connect() as conn:
            deps = await conn.execute(
                text("SELECT * FROM unity_mods_dependencies ORDER BY 1,2,3")
            )
            conflicts = await conn.execute(
                text("SELECT * FROM unity_mods_conflicts ORDER BY 1,2")
            )
            return deps.all(), conflicts.all()

    async def test_only_exact_duplicates_are_merged(self):
        await self.make_old_schema()
        await self.migrate()
        self.assertEqual(
            await self.rows(), ([(1, 2, 1), (1, 3, 0), (2, 1, 0)], [(1, 2), (2, 1)])
        )
        for query in (
            "INSERT INTO unity_mods_dependencies VALUES (1,2,0)",
            "INSERT INTO unity_mods_conflicts VALUES (1,2)",
        ):
            async with self.engine.begin() as conn:
                with self.assertRaises(IntegrityError) as err:
                    await conn.execute(text(query))
                self.assertEqual(err.exception.orig.args[0], 1062)

    async def test_ambiguous_optional_aborts_before_modifications(self):
        await self.make_old_schema()
        async with self.engine.begin() as conn:
            await conn.execute(
                text("INSERT INTO unity_mods_dependencies VALUES (1,2,0)")
            )
        before = await self.rows()
        with self.assertRaises(IntegrityError) as err:
            await self.migrate()
        self.assertEqual(err.exception.orig.args[0], 1062)
        self.assertEqual(await self.rows(), before)

    async def test_concurrent_post_and_put(self):
        async def create(handler):
            try:
                return (await handler(self.post, 1, 2)).status_code
            except standarts.StandardAPIError as exc:
                self.assertEqual(exc.problem.code, "ASSOCIATION_ALREADY_EXISTS")
                return exc.problem.status

        with (
            patch.object(catalog, "AsyncSessionLocal", self.sessions),
            patch.object(links.tools, "access_mods", AsyncMock(return_value=True)),
        ):
            for handler in (links.upsert_mod_dependency, links.upsert_mod_conflict):
                statuses = await asyncio.gather(*(create(handler) for _ in range(6)))
                self.assertEqual(sorted(statuses), [204] + [409] * 5)
                results = await asyncio.gather(
                    *(handler(self.put, 1, 3) for _ in range(6))
                )
                self.assertTrue(all(r.status_code == 204 for r in results))
            await links.upsert_mod_dependency(
                self.put, 1, 2, ModDependencyUpsert(optional=True)
            )
            self.assertEqual(await create(links.upsert_mod_dependency), 409)
            deps = await api_mod.get_mod_dependencies(self.put, 1)
            self.assertEqual(
                deps,
                {
                    "count": 2,
                    "items": [
                        {"mod_id": 2, "optional": True},
                        {"mod_id": 3, "optional": False},
                    ],
                },
            )
            self.assertEqual(
                await self.rows(), ([(1, 2, 1), (1, 3, 0)], [(1, 2), (1, 3)])
            )
