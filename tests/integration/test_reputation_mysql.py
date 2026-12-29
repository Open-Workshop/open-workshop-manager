"""Concurrent rating updates against an explicitly disposable local MySQL database.

Set OW_REPUTATION_TEST_MYSQL_URL to a local mysql+aiomysql URL whose database
name starts with ow_test_. The database must be empty; its tables are removed
after the test. The test never connects to a configured production database.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import multiprocessing
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy import insert, inspect, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from open_workshop_manager import reputation
from open_workshop_manager.mods import api_mod
from open_workshop_manager.modpacks import api_modpack
from open_workshop_manager.social import api_profile
from open_workshop_manager.sql_logic import sql_account as account, sql_catalog as catalog
from scripts.recalculate_vote_ratings import candidate_ids, reconcile_one


MYSQL_URL = os.environ.get("OW_REPUTATION_TEST_MYSQL_URL")


def _vote_in_process(url, voter_id, value, first_read, second_read, release, results):
    async def execute():
        engine = create_async_engine(url, isolation_level="REPEATABLE READ")
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        original_current_vote = reputation._current_vote

        async def current_vote(session, **kwargs):
            result = await original_current_vote(session, **kwargs)
            if voter_id == 1:
                first_read.set()
                if not await asyncio.to_thread(release.wait, 8):
                    raise TimeoutError("test did not release first voter")
            else:
                second_read.set()
            return result

        async def access(request, **_kwargs):
            return SimpleNamespace(owner_id=request.voter_id, vote_for_reputation=SimpleNamespace(value=True))

        try:
            with (
                patch.object(account, "AsyncSessionLocal", sessions),
                patch.object(api_mod.tools, "access_vote_for_reputation", side_effect=access),
                patch.object(api_mod.tools, "access_mods", AsyncMock(return_value=True)),
                patch.object(api_mod.mod_events, "enqueue_mod_event", AsyncMock()),
                patch.object(reputation, "_current_vote", side_effect=current_vote),
            ):
                await asyncio.wait_for(api_mod.put_mod_rating(
                    SimpleNamespace(url="http://local.test/", voter_id=voter_id),
                    7, api_mod.RatingVoteUpsert(value=value),
                ), 10)
            results.put((voter_id, "ok"))
        except Exception as exc:
            results.put((voter_id, repr(exc)))
        finally:
            await engine.dispose()

    asyncio.run(execute())


@unittest.skipUnless(MYSQL_URL, "set OW_REPUTATION_TEST_MYSQL_URL to an empty local test database")
class ConcurrentVoteMySQLTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        url = make_url(MYSQL_URL)
        if (url.drivername != "mysql+aiomysql" or url.host not in {"localhost", "127.0.0.1", "::1"}
                or not (url.database or "").startswith("ow_test_")):
            self.fail("test requires a local, explicitly named ow_test_ database")
        self.engine = create_async_engine(url, isolation_level="REPEATABLE READ")
        async with self.engine.begin() as conn:
            existing = await conn.run_sync(lambda sync: inspect(sync).get_table_names())
            if existing:
                self.fail("test database must be empty")
            await conn.run_sync(catalog.Base.metadata.create_all)
            await conn.run_sync(account.Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.sessions.begin() as session:
            session.add_all([
                account.Account(id=1, username="voter1", registration_date=datetime.datetime.now()),
                account.Account(id=2, username="voter2", registration_date=datetime.datetime.now()),
                account.Account(id=3, username="target", registration_date=datetime.datetime.now()),
                catalog.Mod(id=7, name="Mod", size_direct=0, size_torrent=0, condition=0, public=0, source="local", downloads=0, adult=False),
                catalog.Game(id=2, name="Game", type="game", mods_downloads=0, mods_count=0, source="local"),
                catalog.Modpack(id=17, name="Pack", game=2, condition=0, public=0, source="local", downloads=0, adult=False),
            ])

    async def asyncTearDown(self):
        async with self.engine.begin() as conn:
            await conn.run_sync(account.Base.metadata.drop_all)
            await conn.run_sync(catalog.Base.metadata.drop_all)
        await self.engine.dispose()

    async def _concurrent_votes(self, target_type, first_voter, second_voter, first_value, second_value, *, real_events=False):
        first_read = asyncio.Event()
        second_read = asyncio.Event()
        release_first = asyncio.Event()
        original_current_vote = reputation._current_vote

        async def current_vote(session, *, voter_id, target_type, target_id):
            result = await original_current_vote(session, voter_id=voter_id, target_type=target_type, target_id=target_id)
            if not first_read.is_set():
                first_read.set()
                await release_first.wait()
            else:
                second_read.set()
            return result

        async def access(request, **_kwargs):
            return SimpleNamespace(authenticated=True, owner_id=request.voter_id,
                                   vote_for_reputation=SimpleNamespace(value=True))

        async def call(voter, value):
            request = SimpleNamespace(url="http://local.test/", voter_id=voter)
            payload = api_mod.RatingVoteUpsert(value=value)
            if target_type == "mod":
                return await api_mod.put_mod_rating(request, 7, payload)
            if target_type == "modpack":
                return await api_modpack.put_modpack_rating(request, 17, payload)
            return await api_profile.put_profile_rating(request, 3, payload)

        with (
            patch.object(account, "AsyncSessionLocal", self.sessions),
            patch.object(api_mod.tools, "access_vote_for_reputation", side_effect=access),
            patch.object(api_mod.tools, "access_mods", AsyncMock(return_value=True)),
            patch.object(api_mod.tools, "access_modpacks", AsyncMock(return_value=True)),
            patch.object(api_mod.tools, "access_profile", side_effect=access),
            patch.object(api_mod.mod_events, "enqueue_mod_event", api_mod.mod_events.enqueue_mod_event if real_events else AsyncMock()),
            patch.object(reputation, "_current_vote", side_effect=current_vote),
        ):
            first = asyncio.create_task(call(first_voter, first_value))
            await asyncio.wait_for(first_read.wait(), 3)
            second = asyncio.create_task(call(second_voter, second_value))
            try:
                await asyncio.wait_for(second_read.wait(), 0.5)
            except TimeoutError:
                # With row locking the second request cannot read its vote yet.
                pass
            finally:
                release_first.set()
            return await asyncio.wait_for(asyncio.gather(first, second), 5)

    async def test_votes_release_single_mysql_connection_before_access_callback(self):
        # Access's callback needs a connection from the same Manager pool.
        engine = create_async_engine(MYSQL_URL, pool_size=1, max_overflow=0, pool_timeout=1)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        callbacks = []

        async def vote_access(request, **_kwargs):
            return SimpleNamespace(owner_id=request.voter_id, vote_for_reputation=SimpleNamespace(value=True))

        async def callback(**_kwargs):
            async with sessions() as session:
                await session.execute(select(account.Account.id).where(account.Account.id == 1))
                callbacks.append(True)
                await asyncio.sleep(0.05)
            return True

        async def vote(voter_id, is_mod):
            request = SimpleNamespace(url="http://local.test/", voter_id=voter_id)
            payload = api_mod.RatingVoteUpsert(value=1)
            if is_mod:
                return await api_mod.put_mod_rating(request, 7, payload)
            return await api_modpack.put_modpack_rating(request, 17, payload)

        try:
            with (
                patch.object(account, "AsyncSessionLocal", sessions),
                patch.object(api_mod.tools, "access_vote_for_reputation", side_effect=vote_access),
                patch.object(api_mod.tools, "access_mods", side_effect=callback),
                patch.object(api_mod.tools, "access_modpacks", side_effect=callback),
                patch.object(api_mod.mod_events, "enqueue_mod_event", AsyncMock()),
            ):
                results = await asyncio.wait_for(asyncio.gather(vote(1, True), vote(2, False)), 5)
            self.assertEqual(len(callbacks), 2)
            self.assertEqual([result.rating for result in results], [100, 100])
        finally:
            await engine.dispose()

    async def test_vote_is_durable_when_broker_is_unavailable(self):
        request = SimpleNamespace(url="http://local.test/", voter_id=1)
        rights = SimpleNamespace(owner_id=1, vote_for_reputation=SimpleNamespace(value=True))
        with (
            patch.object(account, "AsyncSessionLocal", self.sessions),
            patch.object(api_mod.tools, "access_vote_for_reputation", AsyncMock(return_value=rights)),
            patch.object(api_mod.tools, "access_mods", AsyncMock(return_value=True)),
            patch.object(api_mod.mod_events, "_enabled", return_value=True),
            patch.object(api_mod.mod_events, "_jetstream", None),
        ):
            try:
                result = await api_mod.put_mod_rating(request, 7, api_mod.RatingVoteUpsert(value=1))
            except RuntimeError as error:
                async with self.sessions() as session:
                    votes = (await session.execute(select(account.ReputationVote))).scalars().all()
                self.fail(f"request failed after committing {len(votes)} vote(s): {error}")
        self.assertEqual(result.rating, 100)
        async with self.sessions() as session:
            votes = (await session.execute(select(account.ReputationVote))).scalars().all()
            events = (await session.execute(select(catalog.ModEventOutbox))).scalars().all()
        self.assertEqual(len(votes), 1)
        self.assertEqual([(event.event_type, event.mod_id) for event in events], [("rated", 7)])

    async def test_concurrent_vote_events_follow_the_commit_order(self):
        with patch.object(api_mod.mod_events, "_enabled", return_value=True):
            await self._concurrent_votes("mod", 1, 2, 1, -1, real_events=True)
        async with self.sessions() as session:
            rows = (await session.execute(select(catalog.ModEventOutbox).order_by(catalog.ModEventOutbox.id))).scalars().all()
        self.assertEqual([json.loads(row.payload)["rating"] for row in rows], [100, 50])

    async def _publish_file(self):
        async with self.sessions.begin() as session:
            mod = await session.get(catalog.Mod, 7)
            mod.game = 2
            mod.size_direct = 10
            await session.flush()
            session.add(
                catalog.ModVersion(
                    id=8,
                    mod_id=7,
                    game_id=2,
                    request_id="r",
                    name="first",
                    status="published",
                    version_order=1,
                )
            )
            await session.flush()
            session.add(
                catalog.ModBuild(
                    id=9,
                    mod_id=7,
                    game_id=2,
                    version_id=8,
                    request_id="b",
                    file_ref="mods/7/builds/test",
                    filename="file.zip",
                    pack_format="zip",
                    size_direct=10,
                    status="published",
                )
            )

    async def test_file_deletion_requires_commit_and_retries_with_same_key(self):
        await self._publish_file()
        request = SimpleNamespace(url="http://local.test/")
        rights = SimpleNamespace(authenticated=True, delete=SimpleNamespace(value=True))
        queue = catalog.ModFileDeletion
        async with self.sessions.begin() as s:
            s.add(
                catalog.Resource(
                    type="image",
                    owner_type="mods",
                    owner_id=7,
                    url="local/mods/7/3.webp",
                )
            )
        with (
            patch.object(catalog, "AsyncSessionLocal", self.sessions),
            patch.object(
                api_mod.tools, "access_mod_action", AsyncMock(return_value=rights)
            ),
            patch.object(api_mod.tools, "storage_file_delete", AsyncMock()) as remove,
            patch.object(api_mod.mod_events, "enqueue_mod_event", AsyncMock()) as event,
        ):
            event.side_effect = RuntimeError("transaction failure")
            with self.assertRaisesRegex(RuntimeError, "transaction failure"):
                await api_mod.delete_mod(request, 7)
            async with self.sessions() as s:
                self.assertIsNotNone(await s.get(catalog.ModBuild, 9))
                self.assertIsNotNone(await s.scalar(select(catalog.Resource)))
                self.assertIsNone(await s.scalar(select(queue)))
            event.side_effect = None
            await api_mod.delete_mod(request, 7)
            remove.assert_not_awaited()
            async with self.sessions() as s:
                self.assertIsNone(await s.scalar(select(catalog.Resource)))
                self.assertEqual(
                    set((await s.scalars(select(queue.path))).all()),
                    {"mods/7/builds/test", "mods/7/3.webp"},
                )
            remove.side_effect = [False, True, True]
            process = api_mod.file_deletion.process_one
            self.assertTrue(await process())
            self.assertTrue(await process())
            self.assertFalse(await process())
            async with self.sessions.begin() as s:
                pending = (await s.scalars(select(queue))).one()
                pending.retry_at = datetime.datetime(2020, 1, 1)
            self.assertTrue(await process())
            self.assertFalse(await process())
            self.assertEqual(remove.await_args_list[0], remove.await_args_list[2])
            self.assertNotEqual(remove.await_args_list[0], remove.await_args_list[1])

    async def test_mod_change_download_and_delete_enqueue_in_same_transactions(self):
        await self._publish_file()
        request = SimpleNamespace(url="http://local.test/")
        rights = SimpleNamespace(authenticated=True, delete=SimpleNamespace(value=True))
        with (
            patch.object(catalog, "AsyncSessionLocal", self.sessions),
            patch.object(api_mod.tools, "access_mods", AsyncMock(return_value=True)),
            patch.object(api_mod.tools, "access_mod_action", AsyncMock(return_value=rights)),
            patch.object(api_mod.tools, "delete_resources", AsyncMock(return_value=True)),
            patch.object(api_mod.tools, "storage_file_delete", AsyncMock(return_value=True)),
            patch.object(api_mod.mod_events, "_enabled", return_value=True),
        ):
            await api_mod.patch_mod(request, 7, api_mod.ModPatch(name="Updated"))
            await api_mod._register_download(request, 7, 9)
            await api_mod.delete_mod(request, 7)
        async with self.sessions() as session:
            events = (await session.execute(select(catalog.ModEventOutbox).order_by(catalog.ModEventOutbox.id))).scalars().all()
            mod = await session.get(catalog.Mod, 7)
        self.assertIsNone(mod)
        self.assertEqual([event.event_type for event in events], ["changed", "downloaded", "deleted"])
        self.assertTrue(all(json.loads(event.payload)["title"] == "Updated" for event in events))

    async def test_concurrent_mod_changes_enqueue_the_committed_visibility(self):
        first_read, release = asyncio.Event(), asyncio.Event()
        sessions = self.sessions
        count = 0

        class GateSession:
            def __init__(self):
                nonlocal count
                count += 1
                self.number, self.inner = count, sessions()

            async def __aenter__(self):
                await self.inner.__aenter__()
                return self

            async def __aexit__(self, *args):
                return await self.inner.__aexit__(*args)

            def __getattr__(self, name):
                return getattr(self.inner, name)

            async def get(self, entity, ident, **kwargs):
                row = await self.inner.get(entity, ident, **kwargs)
                if self.number == 1 and entity is catalog.Mod:
                    first_read.set()
                    await asyncio.wait_for(release.wait(), 5)
                return row

        request = SimpleNamespace(url="http://local.test/")
        with (
            patch.object(catalog, "AsyncSessionLocal", GateSession),
            patch.object(api_mod.tools, "access_mods", AsyncMock(return_value=True)),
            patch.object(api_mod.mod_events, "_enabled", return_value=True),
        ):
            first = asyncio.create_task(api_mod.patch_mod(request, 7, api_mod.ModPatch(name="Renamed")))
            await asyncio.wait_for(first_read.wait(), 5)
            second = asyncio.create_task(api_mod.patch_mod(request, 7, api_mod.ModPatch(public=2)))
            try:
                await asyncio.wait_for(asyncio.shield(second), 0.5)
            except TimeoutError:
                pass
            finally:
                release.set()
            await asyncio.wait_for(asyncio.gather(first, second), 5)
        async with self.sessions() as session:
            events = (await session.execute(select(catalog.ModEventOutbox).order_by(catalog.ModEventOutbox.id))).scalars().all()
            mod = await session.get(catalog.Mod, 7)
        self.assertEqual(mod.public, 2)
        self.assertEqual(json.loads(events[-1].payload)["public"], 2)

    async def test_download_event_does_not_restore_stale_visibility(self):
        await self._publish_file()
        first_read, release = asyncio.Event(), asyncio.Event()
        sessions = self.sessions
        count = 0

        class GateSession:
            def __init__(self):
                nonlocal count
                count += 1
                self.number, self.inner = count, sessions()

            async def __aenter__(self):
                await self.inner.__aenter__()
                return self

            async def __aexit__(self, *args):
                return await self.inner.__aexit__(*args)

            def __getattr__(self, name):
                return getattr(self.inner, name)

            async def get(self, entity, ident, **kwargs):
                row = await self.inner.get(entity, ident, **kwargs)
                if self.number == 1 and entity is catalog.Mod:
                    first_read.set()
                    await asyncio.wait_for(release.wait(), 5)
                return row

        request = SimpleNamespace(url="http://local.test/")
        with (
            patch.object(catalog, "AsyncSessionLocal", GateSession),
            patch.object(api_mod.tools, "access_mods", AsyncMock(return_value=True)),
            patch.object(api_mod.mod_events, "_enabled", return_value=True),
        ):
            download = asyncio.create_task(api_mod._register_download(request, 7, 9))
            await asyncio.wait_for(first_read.wait(), 5)
            change = asyncio.create_task(api_mod.patch_mod(request, 7, api_mod.ModPatch(public=2)))
            try:
                await asyncio.wait_for(asyncio.shield(change), 0.5)
            except TimeoutError:
                pass
            finally:
                release.set()
            await asyncio.wait_for(asyncio.gather(download, change), 5)
        async with self.sessions() as session:
            events = (await session.execute(select(catalog.ModEventOutbox).order_by(catalog.ModEventOutbox.id))).scalars().all()
            mod = await session.get(catalog.Mod, 7)
        self.assertEqual(mod.public, 2)
        self.assertEqual(json.loads(events[-1].payload)["public"], 2)

    async def test_delete_event_uses_current_mod_visibility(self):
        resource_delete_started, release = asyncio.Event(), asyncio.Event()

        async def enqueue_files(_session, _mod_id):
            resource_delete_started.set()
            await asyncio.wait_for(release.wait(), 5)
            return True

        request = SimpleNamespace(url="http://local.test/")
        rights = SimpleNamespace(authenticated=True, delete=SimpleNamespace(value=True))
        with (
            patch.object(catalog, "AsyncSessionLocal", self.sessions),
            patch.object(
                api_mod.tools, "access_mod_action", AsyncMock(return_value=rights)
            ),
            patch.object(api_mod.file_deletion, "enqueue", side_effect=enqueue_files),
            patch.object(
                api_mod.tools, "storage_file_delete", AsyncMock(return_value=True)
            ),
            patch.object(api_mod.mod_events, "_enabled", return_value=True),
        ):
            deleting = asyncio.create_task(api_mod.delete_mod(request, 7))
            await asyncio.wait_for(resource_delete_started.wait(), 5)
            async def concurrent_change():
                async with self.sessions.begin() as session:
                    mod = await session.get(catalog.Mod, 7, with_for_update=True)
                    if mod is not None:
                        mod.public = 2
                    return mod is not None

            change = asyncio.create_task(concurrent_change())
            try:
                await asyncio.sleep(0.1)
                self.assertFalse(change.done())
            finally:
                release.set()
            await asyncio.wait_for(deleting, 5)
            self.assertFalse(await change)
        async with self.sessions() as session:
            event = (await session.execute(select(catalog.ModEventOutbox))).scalar_one()
        self.assertEqual(json.loads(event.payload)["public"], 0)

    async def test_draft_is_not_counted_as_a_download(self):
        await self._publish_file()
        async with self.sessions.begin() as session:
            mod = await session.get(catalog.Mod, 7)
            mod.condition = 1
        with (
            patch.object(catalog, "AsyncSessionLocal", self.sessions),
            patch.object(api_mod.tools, "access_mods", AsyncMock(return_value=True)),
            patch.object(api_mod.mod_events, "_enabled", return_value=True),
        ):
            with self.assertRaises(api_mod.standarts.NotFoundError):
                await api_mod._register_download(
                    SimpleNamespace(url="http://local.test/"), 7, 9
                )
        async with self.sessions() as session:
            self.assertIsNone(await session.scalar(select(catalog.ModEventOutbox)))
            self.assertEqual((await session.get(catalog.Mod, 7)).downloads, 0)

    async def test_rating_event_preserves_draft_condition(self):
        async with self.sessions.begin() as session:
            mod = await session.get(catalog.Mod, 7)
            mod.condition = 1
        rights = SimpleNamespace(owner_id=1, vote_for_reputation=SimpleNamespace(value=True))
        with (
            patch.object(account, "AsyncSessionLocal", self.sessions),
            patch.object(api_mod.tools, "access_vote_for_reputation", AsyncMock(return_value=rights)),
            patch.object(api_mod.tools, "access_mods", AsyncMock(return_value=True)),
            patch.object(api_mod.mod_events, "_enabled", return_value=True),
        ):
            await api_mod.put_mod_rating(SimpleNamespace(url="http://local.test/"), 7, api_mod.RatingVoteUpsert(value=1))
        async with self.sessions() as session:
            event = (await session.execute(select(catalog.ModEventOutbox))).scalar_one()
        self.assertEqual(json.loads(event.payload)["condition"], 1)

    async def test_parallel_votes_match_persisted_aggregates(self):
        for kind, model, item_id in (("mod", catalog.Mod, 7), ("modpack", catalog.Modpack, 17),
                                     ("profile", account.Account, 3)):
            with self.subTest(kind=kind):
                await self._concurrent_votes(kind, 1, 2, 1, -1)
                async with self.sessions() as session:
                    item = await session.get(model, item_id)
                    votes = (await session.execute(select(account.ReputationVote).where(
                        account.ReputationVote.target_type == kind,
                        account.ReputationVote.target_id == item_id,
                    ))).scalars().all()
                    self.assertEqual(sorted(v.value for v in votes), [-1, 1])
                    self.assertEqual(item.rating, 50)
                    if kind == "profile":
                        self.assertEqual(item.votes_count, 2)

                # The same voter changes and then removes their vote while
                # another voter's existing vote remains untouched.
                await self._concurrent_votes(kind, 1, 1, -1, 0)
                await self._concurrent_votes(kind, 2, 2, -1, -1)
                async with self.sessions() as session:
                    item = await session.get(model, item_id)
                    votes = (await session.execute(select(account.ReputationVote).where(
                        account.ReputationVote.target_type == kind,
                        account.ReputationVote.target_id == item_id,
                    ))).scalars().all()
                    self.assertEqual([(v.voter_id, v.value) for v in votes], [(2, -1)])
                    self.assertEqual(item.rating, 0)
                    if kind == "profile":
                        self.assertEqual(item.votes_count, 1)

    async def test_parallel_votes_from_same_account_do_not_conflict(self):
        await self._concurrent_votes("mod", 1, 1, 1, -1)
        async with self.sessions() as session:
            mod = await session.get(catalog.Mod, 7)
            votes = (await session.execute(select(account.ReputationVote).where(
                account.ReputationVote.target_type == "mod", account.ReputationVote.target_id == 7,
            ))).scalars().all()
            self.assertEqual([v.value for v in votes], [-1])
            self.assertEqual(mod.rating, 0)

    async def test_two_manager_processes_update_same_rating(self):
        context = multiprocessing.get_context("spawn")
        first_read, second_read, release = context.Event(), context.Event(), context.Event()
        results = context.Queue()
        first = context.Process(target=_vote_in_process, args=(MYSQL_URL, 1, 1, first_read, second_read, release, results))
        second = context.Process(target=_vote_in_process, args=(MYSQL_URL, 2, -1, first_read, second_read, release, results))
        first.start()
        try:
            self.assertTrue(await asyncio.to_thread(first_read.wait, 8))
            second.start()
            await asyncio.to_thread(second_read.wait, 0.7)
            release.set()
            await asyncio.to_thread(first.join, 12)
            await asyncio.to_thread(second.join, 12)
            self.assertEqual(first.exitcode, 0)
            self.assertEqual(second.exitcode, 0)
            outcomes = {results.get(timeout=2), results.get(timeout=2)}
            self.assertEqual(outcomes, {(1, "ok"), (2, "ok")})
            async with self.sessions() as session:
                mod = await session.get(catalog.Mod, 7)
                self.assertEqual(mod.rating, 50)
        finally:
            release.set()
            for process in (first, second):
                if process.is_alive():
                    process.terminate()
                    await asyncio.to_thread(process.join, 3)
            results.close()

    async def test_recalculation_previews_and_includes_unvoted_targets(self):
        now = datetime.datetime.now()
        async with self.sessions.begin() as session:
            mod = await session.get(catalog.Mod, 7)
            mod.rating = 1
            session.add(catalog.Mod(id=8, name="unvoted", size_direct=0, size_torrent=0, rating=83, condition=0,
                                    public=0, source="local", downloads=0, adult=False))
            session.add(catalog.Modpack(id=18, name="unvoted pack", game=2, rating=67, condition=0,
                                       public=0, source="local", downloads=0, adult=False))
            unvoted_profile = await session.get(account.Account, 2)
            unvoted_profile.rating, unvoted_profile.votes_count = 45, 1
            session.add(account.ReputationVote(voter_id=1, target_type="mod", target_id=7,
                                               value=1, created_at=now, updated_at=now))
            session.add(account.ReputationVote(voter_id=1, target_type="profile", target_id=3,
                                               value=1, created_at=now, updated_at=now))
        self.assertEqual([value async for value in candidate_ids(self.sessions, "mod")], [7, 8])
        self.assertEqual([value async for value in candidate_ids(self.sessions, "modpack")], [18])
        self.assertEqual([value async for value in candidate_ids(self.sessions, "profile")], [2, 3])
        self.assertEqual(await reconcile_one(self.sessions, "mod", 7, apply=False), ((1, None), (100, None)))
        async with self.sessions() as session:
            self.assertEqual((await session.get(catalog.Mod, 7)).rating, 1)
            self.assertEqual((await session.get(catalog.Mod, 8)).rating, 83)
        self.assertEqual(await reconcile_one(self.sessions, "mod", 7, apply=True), ((1, None), (100, None)))
        self.assertEqual(await reconcile_one(self.sessions, "mod", 8, apply=True), ((83, None), (0, None)))
        async with self.sessions() as session:
            self.assertEqual((await session.get(catalog.Mod, 7)).rating, 100)
            self.assertEqual((await session.get(catalog.Mod, 8)).rating, 0)
        self.assertEqual(await reconcile_one(self.sessions, "profile", 3, apply=False), ((0, 0), (100, 1)))
        self.assertEqual(await reconcile_one(self.sessions, "profile", 3, apply=True), ((0, 0), (100, 1)))
        self.assertEqual(await reconcile_one(self.sessions, "profile", 2, apply=True), ((45, 1), (0, 0)))
        async with self.sessions() as session:
            profile = await session.get(account.Account, 3)
            self.assertEqual((profile.rating, profile.votes_count), (100, 1))

    async def test_recalculation_pages_candidates_without_skipping_boundaries(self):
        mismatched = {100, 1098, 1099, 1100, 1104}
        async with self.sessions.begin() as session:
            await session.execute(insert(catalog.Mod), [
                dict(id=ident, name="mod", size_direct=0, size_torrent=0, rating=50 if ident in mismatched else 0,
                     condition=0, public=0, source="local", downloads=0, adult=False)
                for ident in range(100, 1105)
            ])
        self.assertEqual([value async for value in candidate_ids(self.sessions, "mod")], sorted(mismatched))


if __name__ == "__main__":
    unittest.main()
