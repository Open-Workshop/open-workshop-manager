"""Game deletion against a disposable, local MySQL database."""
import asyncio
import datetime
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy import inspect, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from open_workshop_manager.games import api_game, deletion
from open_workshop_manager.sql_logic import sql_catalog as catalog
from open_workshop_manager.sql_logic import sql_account as account
from scripts.ensure_game_deletion_state import check_and_install

MYSQL_URL = os.environ.get("OW_SESSION_TEST_MYSQL_URL")


@unittest.skipUnless(MYSQL_URL, "requires an empty local ow_test_ MySQL database")
class GameDeletionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        url = make_url(MYSQL_URL)
        if url.drivername != "mysql+aiomysql" or url.host not in {"localhost", "127.0.0.1", "::1"} or not (url.database or "").startswith("ow_test_"):
            self.fail("test requires a local, explicitly named ow_test_ database")
        self.engine = create_async_engine(url, isolation_level="REPEATABLE READ")
        async with self.engine.begin() as conn:
            if await conn.run_sync(lambda c: inspect(c).get_table_names()):
                self.fail("test database must be empty")
            await conn.run_sync(catalog.Base.metadata.create_all)
            await conn.run_sync(account.Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.sessions.begin() as session:
            session.add(catalog.Game(id=1, name="Game", type="game", mods_count=0, mods_downloads=0, source="local"))
            session.add_all([
                catalog.Resource(id=1, owner_type="games", owner_id=1, type="image", url="local/games/1/1.webp", sort_order=0),
                catalog.Resource(id=2, owner_type="games", owner_id=1, type="image", url="local/games/1/2.webp", sort_order=1),
            ])
        self.request = SimpleNamespace(url="http://test/games/1")

    async def asyncTearDown(self):
        async with self.engine.begin() as conn:
            await conn.run_sync(account.Base.metadata.drop_all)
            await conn.run_sync(catalog.Base.metadata.drop_all)
        await self.engine.dispose()

    async def mark_deleting(self):
        access = SimpleNamespace(delete=SimpleNamespace(value=True))
        with patch.object(catalog, "AsyncSessionLocal", self.sessions), patch.object(api_game.tools, "access_game_action", AsyncMock(return_value=access)), patch.object(api_game.tools, "require_access_right"):
            result = await api_game.delete_game(self.request, 1)
        self.assertEqual(result.status_code, 202)

    async def run_worker(self, delete_mock):
        with patch.object(catalog, "AsyncSessionLocal", self.sessions), patch.object(deletion.settings, "game_deletion_retry_seconds", return_value=30), patch.object(deletion.tools, "storage_file_delete", delete_mock):
            return await deletion.process_one()

    async def reset_retry(self):
        async with self.sessions.begin() as session:
            await session.execute(update(catalog.Game).values(deletion_retry_at=datetime.datetime.now() - datetime.timedelta(seconds=1)))

    async def test_partial_failure_is_retried_and_game_remains_visible(self):
        await self.mark_deleting()
        mock = AsyncMock(side_effect=[True, False])
        await self.run_worker(mock)
        async with self.sessions() as session:
            game = await session.get(catalog.Game, 1)
            self.assertEqual(game.condition, 1)
            self.assertEqual((await session.execute(select(catalog.Resource.id))).scalars().all(), [2])
        await self.reset_retry()
        await self.run_worker(AsyncMock(return_value=True))
        async with self.sessions() as session:
            self.assertIsNone(await session.get(catalog.Game, 1))
            self.assertEqual((await session.execute(select(catalog.Resource.id))).scalars().all(), [])

    async def test_active_upload_must_finish_before_cleanup(self):
        async with self.sessions.begin() as session:
            session.add(catalog.UploadJob(id="upload", kind="resource_image", status="created", transfer_url="x", ws_url="x", owner_type="resource", owner_id=1, resource_id=1))
        await self.mark_deleting()
        mock = AsyncMock(return_value=True)
        await self.run_worker(mock)
        mock.assert_not_awaited()
        async with self.sessions.begin() as session:
            job = await session.get(catalog.UploadJob, "upload")
            job.status = "completed"
        await self.reset_retry()
        await self.run_worker(mock)
        self.assertEqual(mock.await_count, 2)

    async def test_new_work_rejected_after_delete_started(self):
        await self.mark_deleting()
        async with self.sessions() as session:
            with self.assertRaises(api_game.standarts.ConflictError) as raised:
                await deletion.require_active_game(session, 1, self.request)
            self.assertEqual(raised.exception.problem.code, "GAME_DELETING")

    async def test_game_with_mod_or_modpack_cannot_be_marked_for_deletion(self):
        async with self.sessions.begin() as session:
            session.add(catalog.Mod(id=10, name="Draft", size_direct=0, size_torrent=0, condition=1, public=0, source="local", downloads=0, game=1, adult=False))
        with self.assertRaises(api_game.standarts.ConflictError) as raised:
            await self.mark_deleting()
        self.assertEqual(raised.exception.problem.code, "GAME_NOT_EMPTY")
        async with self.sessions() as session:
            self.assertEqual((await session.get(catalog.Game, 1)).condition, 0)
            self.assertIsNotNone(await session.get(catalog.Mod, 10))

    async def test_worker_stops_if_a_mod_appears_after_delete_was_accepted(self):
        await self.mark_deleting()
        async with self.sessions.begin() as session:
            session.add(catalog.Mod(id=10, name="Draft", size_direct=0, size_torrent=0, condition=1, public=0, source="local", downloads=0, game=1, adult=False))
        storage = AsyncMock(return_value=True)
        await self.run_worker(storage)
        storage.assert_not_awaited()
        async with self.sessions() as session:
            self.assertEqual((await session.get(catalog.Game, 1)).condition, 1)
            self.assertIsNotNone(await session.get(catalog.Mod, 10))

    async def test_schema_preview_and_install_are_idempotent(self):
        async with self.engine.begin() as conn:
            await conn.execute(text("ALTER TABLE games DROP INDEX ix_games_deletion_queue, DROP COLUMN deletion_retry_at, DROP COLUMN `condition`"))
        await check_and_install(self.engine, apply=False)
        async with self.engine.connect() as conn:
            columns = await conn.run_sync(lambda c: {x["name"] for x in inspect(c).get_columns("games")})
        self.assertNotIn("condition", columns)
        await check_and_install(self.engine, apply=True)
        await check_and_install(self.engine, apply=True)
        async with self.sessions() as session:
            self.assertEqual((await session.get(catalog.Game, 1)).condition, 0)

    async def test_workers_do_not_delete_same_resource_concurrently(self):
        await self.mark_deleting()
        entered, release = asyncio.Event(), asyncio.Event()
        async def storage(**_kwargs):
            entered.set()
            await release.wait()
            return True
        mock = AsyncMock(side_effect=storage)
        first = asyncio.create_task(self.run_worker(mock))
        await asyncio.wait_for(entered.wait(), 5)
        self.assertFalse(await asyncio.wait_for(self.run_worker(mock), 5))
        release.set()
        await asyncio.wait_for(first, 5)
        self.assertEqual(mock.await_count, 2)
