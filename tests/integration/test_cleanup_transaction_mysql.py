"""Exercise draft cleanup and rollback against an isolated local MySQL database."""

import datetime
import os
import unittest
from unittest.mock import patch

from sqlalchemy import event, insert, inspect, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from open_workshop_manager import main
from open_workshop_manager.sql_logic import sql_account as account
from open_workshop_manager.sql_logic import sql_catalog as catalog

MYSQL_URL = os.environ.get("OW_TRANSACTION_TEST_MYSQL_URL")


@unittest.skipUnless(MYSQL_URL, "requires the isolated local transaction test database")
class CleanupTransactionMySQLTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        url = make_url(MYSQL_URL)
        if (url.drivername != "mysql+aiomysql" or url.host not in {"localhost", "127.0.0.1"}
                or url.database != "ow_test_txn_atomicity"):
            self.fail("test requires the local isolated ow_test_txn_atomicity database")
        self.engine = create_async_engine(url)
        self.account_tables = [account.RightsSet.__table__, account.Account.__table__, account.mod_and_author]
        self.catalog_tables = [
            catalog.Game.__table__,
            catalog.TagGroup.__table__,
            catalog.Tag.__table__,
            catalog.TagTranslation.__table__,
            catalog.Mod.__table__,
            catalog.UploadJob.__table__,
            catalog.mods_tags,
            catalog.ModVersion.__table__,
            catalog.ModBuild.__table__,
        ]
        async with self.engine.begin() as conn:
            if await conn.run_sync(lambda sync: inspect(sync).get_table_names()):
                self.fail("MySQL test database must be empty")
            await conn.run_sync(lambda sync: account.Base.metadata.create_all(sync, tables=self.account_tables))
            await conn.run_sync(lambda sync: catalog.Base.metadata.create_all(sync, tables=self.catalog_tables))
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        old = datetime.datetime(2020, 1, 1)
        async with self.sessions.begin() as session:
            session.add(account.Account(id=1, username="owner", registration_date=old))
            session.add(catalog.Game(id=1, name="game", type="game", source="local",
                                     mods_downloads=0, mods_count=0))
            await session.flush()
            session.add(catalog.Tag(language="en", id=1, name="tag", game_id=1))
            for mod_id in (1, 2):
                session.add(catalog.Mod(id=mod_id, name="draft", size_direct=0, size_torrent=0, rating=0, condition=1,
                                        public=0, source="local", downloads=0, adult=False,
                                        date_creation=old, game=1))
            session.add(catalog.UploadJob(id="pending", kind="mod_archive", status="created",
                                          transfer_url="x", ws_url="x", owner_id=1))
            await session.flush()
            await session.execute(insert(account.mod_and_author), [
                {"user_id": 1, "mod_id": 1, "owner": True},
                {"user_id": 1, "mod_id": 2, "owner": True},
            ])
            await session.execute(insert(catalog.mods_tags).values(mod_id=2, tag_id=1, game_id=1))

    async def asyncTearDown(self):
        async with self.engine.begin() as conn:
            await conn.run_sync(lambda sync: catalog.Base.metadata.drop_all(sync, tables=self.catalog_tables))
            await conn.run_sync(lambda sync: account.Base.metadata.drop_all(sync, tables=self.account_tables))
        await self.engine.dispose()

    async def _state(self):
        async with self.sessions() as session:
            mods = set((await session.execute(select(catalog.Mod.id))).scalars())
            authors = set((await session.execute(select(account.mod_and_author.c.mod_id))).scalars())
            tags = set((await session.execute(select(catalog.mods_tags.c.mod_id))).scalars())
            return mods, authors, tags

    async def test_cleanup_removes_draft_and_authors_together(self):
        with patch.object(catalog, "AsyncSessionLocal", self.sessions):
            await main._cleanup_stale_mods_once()
        self.assertEqual(await self._state(), ({1}, {1}, set()))

    async def test_cleanup_rolls_back_if_author_deletion_fails(self):
        def fail_author_delete(_conn, _cursor, statement, _parameters, _context, _executemany):
            if statement.lower().startswith("delete from mods_and_authors"):
                raise RuntimeError("author cleanup failed")

        event.listen(self.engine.sync_engine, "before_cursor_execute", fail_author_delete)
        try:
            with patch.object(catalog, "AsyncSessionLocal", self.sessions):
                with self.assertRaisesRegex(RuntimeError, "author cleanup failed"):
                    await main._cleanup_stale_mods_once()
        finally:
            event.remove(self.engine.sync_engine, "before_cursor_execute", fail_author_delete)
        self.assertEqual(await self._state(), ({1, 2}, {1, 2}, {2}))
