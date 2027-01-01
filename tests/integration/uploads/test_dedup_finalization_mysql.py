"""Opt-in transaction tests against a dedicated local MySQL database.

Set OW_MANAGER_UPLOAD_TEST_DATABASE_URL to a loopback MySQL URL whose database
name ends in ``_test``. The tests create the required tables if absent
and delete only rows they insert; never point them at real catalog data.
"""

from __future__ import annotations

import asyncio
import datetime
import os
import unittest
import uuid
from unittest.mock import AsyncMock, patch

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.engine import make_url
from starlette.requests import Request

from open_workshop_manager.sql_logic import sql_catalog as catalog
from open_workshop_manager.sql_logic import sql_account as account
from open_workshop_manager.uploads import api_uploads
from open_workshop_manager.mods import versions

URL = os.environ.get("OW_MANAGER_UPLOAD_TEST_DATABASE_URL")


@unittest.skipUnless(URL, "set OW_MANAGER_UPLOAD_TEST_DATABASE_URL for local MySQL")
class DedupFinalizationMySQLTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        parsed = make_url(URL)
        if (
            parsed.drivername != "mysql+aiomysql"
            or parsed.host not in {"127.0.0.1", "localhost", "::1"}
            or not (parsed.database or "").endswith("_test")
        ):
            self.fail("a dedicated local MySQL database ending in _test is required")
        self.engine = create_async_engine(URL)
        async with self.engine.begin() as conn:
            await conn.run_sync(
                lambda sync: catalog.Base.metadata.create_all(
                    sync,
                    tables=[
                        catalog.Game.__table__,
                        catalog.Mod.__table__,
                        catalog.ModVersion.__table__,
                        catalog.ModBuild.__table__,
                        catalog.search_builds,
                        catalog.Modpack.__table__,
                        catalog.modpacks_and_mods,
                        catalog.mods_tags,
                        catalog.TagGroup.__table__,
                        catalog.Tag.__table__,
                        catalog.build_tags,
                        catalog.BuildRelation.__table__,
                        catalog.UploadJob.__table__,
                        catalog.Resource.__table__,
                        catalog.ModEventOutbox.__table__,
                    ],
                )
            )
            await conn.run_sync(
                lambda sync: account.Base.metadata.create_all(
                    sync, tables=[account.RightsSet.__table__, account.Account.__table__, account.mod_and_author]
                )
            )
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.job_id = uuid.uuid4().hex
        async with self.sessions() as session:
            game = catalog.Game(
                name="integration test",
                type="test",
                mods_downloads=0,
                mods_count=0,
                source="local",
            )
            session.add(game)
            await session.flush()
            self.game_id = game.id
            mod = catalog.Mod(
                name="integration test",
                condition=1,
                public=0,
                source="local",
                downloads=0,
                game=game.id,
            )
            session.add(mod)
            await session.flush()
            self.mod_id = mod.id
            version = catalog.ModVersion(
                mod_id=mod.id, game_id=game.id, name="one", request_id="v1"
            )
            session.add(version)
            await session.flush()
            build = catalog.ModBuild(
                version_id=version.id,
                mod_id=mod.id,
                game_id=game.id,
                job_id=self.job_id,
                filename="x.zip",
                pack_format="zip",
                file_ref=f"mods/{mod.id}/builds/{self.job_id}",
                request_id="b1",
            )
            session.add(build)
            await session.flush()
            self.build_id = build.id
            author = account.Account(username=self.job_id[:16], registration_date=datetime.datetime.now())
            session.add(author)
            await session.flush()
            self.author_id = author.id
            await session.execute(account.mod_and_author.insert().values(
                user_id=author.id, mod_id=mod.id, owner=True,
            ))
            session.add(
                catalog.UploadJob(
                    id=self.job_id,
                    kind="mod_archive",
                    status="created",
                    transfer_url="https://example.invalid/upload",
                    ws_url="wss://example.invalid/ws",
                    owner_type="mod",
                    owner_id=mod.id,
                    mode="create",
                    build_id=build.id,
                    request_id=build.request_id,
                    pack_format=build.pack_format,
                    filename=build.filename,
                )
            )
            await session.commit()
        self.receipt = {
            "direct_bytes": 321,
            "torrent_bytes": 321,
            "unpacked_bytes": 654,
            "content_hash": "a" * 64,
            "final_path": f"archive/mods/{self.mod_id}/builds/{self.job_id}",
        }
        self.payload = {
            "job_id": self.job_id,
            "mod_id": self.mod_id,
            "build_id": self.build_id,
            "status": "success",
            "mode": "create",
            "pack_format": "zip",
            "storage_layout": "dedup-v1",
        }
        self.request = Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/internal/storage/transfer-completions",
                "headers": [],
                "query_string": b"",
                "server": ("localhost", 80),
                "scheme": "http",
            }
        )

    async def asyncTearDown(self) -> None:
        async with self.sessions() as session:
            await session.execute(delete(catalog.ModEventOutbox).where(catalog.ModEventOutbox.mod_id == self.mod_id))
            await session.execute(delete(account.mod_and_author).where(account.mod_and_author.c.mod_id == self.mod_id))
            for model, key in (
                (account.Account, self.author_id),
                (catalog.UploadJob, self.job_id),
                (catalog.Mod, self.mod_id),
                (catalog.Game, self.game_id),
            ):
                await session.execute(delete(model).where(model.id == key))
            await session.commit()
        api_uploads.UPLOAD_JOBS.pop(self.job_id, None)
        await self.engine.dispose()

    async def snapshot(self):
        async with self.sessions() as session:
            return (
                (await session.get(catalog.UploadJob, self.job_id)).status,
                (await session.get(catalog.Mod, self.mod_id)).condition,
                (await session.get(catalog.Game, self.game_id)).mods_count,
                (await session.get(account.Account, self.author_id)).author_mods,
            )

    async def test_parallel_retries_only_publish_once(self) -> None:
        ready = asyncio.Event()
        count = 0

        async def move(**_kwargs):
            nonlocal count
            count += 1
            if count == 2:
                ready.set()
            await asyncio.wait_for(ready.wait(), timeout=10)
            return 200, self.receipt, True

        with (
            patch.object(api_uploads.catalog, "AsyncSessionLocal", self.sessions),
            patch.object(api_uploads.tools, "storage_job_move", side_effect=move),
            patch.object(versions.mod_events, "_enabled", return_value=True),
        ):
            responses = await asyncio.wait_for(
                asyncio.gather(
                    *(
                        api_uploads._handle_archive_completion(
                            self.request, self.payload, self.job_id
                        )
                        for _ in range(2)
                    )
                ),
                timeout=15,
            )
        self.assertEqual([r.status_code for r in responses], [200, 200])
        self.assertEqual(await self.snapshot(), ("completed", 1, 0, 0))
        with (
            patch.object(catalog, "AsyncSessionLocal", self.sessions),
            patch.object(versions, "require_edit", AsyncMock()),
            patch.object(versions.mod_events, "_enabled", return_value=True),
        ):
            await asyncio.gather(
                *(
                    versions.publish(
                        self.request, self.mod_id, self.build_id, versions.Publish()
                    )
                    for _ in range(2)
                )
            )
        self.assertEqual(await self.snapshot(), ("completed", 0, 1, 1))
        async with self.sessions() as session:
            events = (await session.execute(select(catalog.ModEventOutbox).where(catalog.ModEventOutbox.mod_id == self.mod_id))).scalars().all()
        self.assertEqual([event.event_type for event in events], ["added"])

    async def test_preflight_waits_for_in_progress_finalization(self) -> None:
        move = AsyncMock()
        with (
            patch.object(api_uploads.catalog, "AsyncSessionLocal", self.sessions),
            patch.object(api_uploads.tools, "storage_job_move", move),
            patch.object(versions.mod_events, "_enabled", return_value=True),
        ):
            async with self.sessions() as completing:
                job = await completing.get(
                    catalog.UploadJob, self.job_id, with_for_update=True
                )
                mod = await completing.get(
                    catalog.Mod, self.mod_id, with_for_update=True
                )
                job.status = "completed"
                mod.condition = 0
                await completing.flush()
                retry = asyncio.create_task(
                    api_uploads._handle_archive_completion(
                        self.request, self.payload, self.job_id
                    )
                )
                await asyncio.sleep(0.2)
                self.assertFalse(
                    retry.done(), "retry must wait for the in-flight transaction"
                )
                await completing.commit()
                response = await asyncio.wait_for(retry, timeout=5)
        self.assertEqual(response.status_code, 200)
        move.assert_not_awaited()
        async with self.sessions() as session:
            events = (await session.execute(select(catalog.ModEventOutbox).where(catalog.ModEventOutbox.mod_id == self.mod_id))).scalars().all()
        self.assertEqual(events, [])

    async def test_finalization_event_uses_current_mod_visibility(self) -> None:
        move_started, release = asyncio.Event(), asyncio.Event()

        async def move(**_kwargs):
            move_started.set()
            await asyncio.wait_for(release.wait(), 5)
            return 200, self.receipt, True

        with (
            patch.object(api_uploads.catalog, "AsyncSessionLocal", self.sessions),
            patch.object(api_uploads.tools, "storage_job_move", side_effect=move),
            patch.object(versions.mod_events, "_enabled", return_value=True),
        ):
            task = asyncio.create_task(api_uploads._handle_archive_completion(self.request, self.payload, self.job_id))
            await asyncio.wait_for(move_started.wait(), 5)
            async with self.sessions.begin() as session:
                await session.execute(update(catalog.Mod).where(catalog.Mod.id == self.mod_id).values(public=2))
            release.set()
            await asyncio.wait_for(task, 5)
            with patch.object(versions, "require_edit", AsyncMock()):
                await versions.publish(
                    self.request, self.mod_id, self.build_id, versions.Publish()
                )
        async with self.sessions() as session:
            event = (await session.execute(select(catalog.ModEventOutbox).where(catalog.ModEventOutbox.mod_id == self.mod_id))).scalar_one()
        import json
        self.assertEqual(json.loads(event.payload)["public"], 2)
        self.assertEqual(await self.snapshot(), ("completed", 0, 1, 0))

    async def test_game_cannot_change_while_upload_is_staged(self):
        from open_workshop_manager import standarts
        from open_workshop_manager.mods import api_mod

        with (
            patch.object(catalog, "AsyncSessionLocal", self.sessions),
            patch.object(api_mod.tools, "require_game_edit", AsyncMock()),
            patch.object(api_mod.tools, "access_mods", AsyncMock()),
            self.assertRaises(standarts.ConflictError) as caught,
        ):
            await api_mod.patch_mod(
                self.request, self.mod_id, api_mod.ModPatch(game_id=self.game_id + 1)
            )
        self.assertEqual(caught.exception.problem.code, "UPLOAD_PENDING")

    async def test_commit_failure_rolls_back_both_job_and_catalog(self) -> None:
        class FailCommitSession(AsyncSession):
            async def commit(self):
                raise RuntimeError("simulated commit failure")

        failing_sessions = async_sessionmaker(
            self.engine, class_=FailCommitSession, expire_on_commit=False
        )
        with (
            patch.object(api_uploads.catalog, "AsyncSessionLocal", failing_sessions),
            patch.object(
                api_uploads.tools,
                "storage_job_move",
                AsyncMock(return_value=(200, self.receipt, True)),
            ),
            patch.object(versions.mod_events, "_enabled", return_value=True),
        ):
            with self.assertRaisesRegex(RuntimeError, "simulated commit failure"):
                await api_uploads._handle_archive_completion(
                    self.request, self.payload, self.job_id
                )
        self.assertEqual(await self.snapshot(), ("created", 1, 0, 0))
        async with self.sessions() as session:
            events = (await session.execute(select(catalog.ModEventOutbox).where(catalog.ModEventOutbox.mod_id == self.mod_id))).scalars().all()
        self.assertEqual(events, [])

    async def test_parallel_image_callbacks_publish_one_resource(self) -> None:
        image_job = uuid.uuid4().hex
        async with self.sessions() as session:
            resource = catalog.Resource(
                type="screenshot",
                sort_order=0,
                url="",
                owner_type="mods",
                owner_id=self.mod_id,
            )
            session.add(resource)
            await session.flush()
            resource_id = resource.id
            session.add(
                catalog.UploadJob(
                    id=image_job,
                    kind="resource_image",
                    status="created",
                    transfer_url="https://example.invalid/upload",
                    ws_url="",
                    owner_type="resource",
                    owner_id=self.mod_id,
                    mode="create",
                    resource_id=resource_id,
                )
            )
            await session.commit()
        payload = {
            "storage_layout": "dedup-v1",
            "status": "success",
            "storage_type": "resource",
            "callback_action": "resource_add",
            "callback_context": {"resource_id": resource_id},
            "target_path": f"mods/{self.mod_id}/{resource_id}.webp",
            "resource_sort_order": 3,
        }
        ready = asyncio.Event()
        count = 0

        async def move(**_kwargs):
            nonlocal count
            count += 1
            if count == 2:
                ready.set()
            await asyncio.wait_for(ready.wait(), timeout=10)
            return 200, {"final_bytes": 52}, True

        try:
            with (
                patch.object(api_uploads.catalog, "AsyncSessionLocal", self.sessions),
                patch.object(api_uploads.tools, "storage_job_move", side_effect=move),
            ):
                responses = await asyncio.wait_for(
                    asyncio.gather(
                        *(
                            api_uploads._handle_dedup_image_completion(
                                self.request, payload, image_job
                            )
                            for _ in range(2)
                        )
                    ),
                    timeout=15,
                )
            self.assertEqual([r.status_code for r in responses], [200, 200])
            async with self.sessions() as session:
                resource = await session.get(catalog.Resource, resource_id)
                job = await session.get(catalog.UploadJob, image_job)
                self.assertEqual(
                    (resource.url, resource.size, resource.sort_order, job.status),
                    (
                        f"local/mods/{self.mod_id}/{resource_id}.webp",
                        52,
                        3,
                        "completed",
                    ),
                )
        finally:
            async with self.sessions() as session:
                await session.execute(
                    delete(catalog.UploadJob).where(catalog.UploadJob.id == image_job)
                )
                await session.execute(
                    delete(catalog.Resource).where(catalog.Resource.id == resource_id)
                )
                await session.commit()

    async def test_avatar_retries_after_account_commit_and_job_commit_failure(
        self,
    ) -> None:
        avatar_job = uuid.uuid4().hex
        async with self.sessions() as session:
            user = account.Account(
                username="upload-test", registration_date=datetime.datetime.now()
            )
            session.add(user)
            await session.flush()
            user_id = user.id
            session.add(
                catalog.UploadJob(
                    id=avatar_job,
                    kind="profile_avatar",
                    status="created",
                    transfer_url="https://example.invalid/upload",
                    ws_url="",
                    owner_type="profile",
                    owner_id=user_id,
                    mode="replace",
                )
            )
            await session.commit()
        payload = {
            "storage_layout": "dedup-v1",
            "status": "success",
            "storage_type": "avatar",
            "callback_action": "avatar_set",
            "callback_context": {"user_id": user_id},
            "target_path": f"{user_id}.webp",
        }

        class FailCommitSession(AsyncSession):
            async def commit(self):
                raise RuntimeError("simulated catalog commit failure")

        failing_sessions = async_sessionmaker(
            self.engine, class_=FailCommitSession, expire_on_commit=False
        )
        try:
            with (
                patch.object(
                    api_uploads.catalog, "AsyncSessionLocal", failing_sessions
                ),
                patch.object(api_uploads.account, "AsyncSessionLocal", self.sessions),
                patch.object(
                    api_uploads.tools,
                    "storage_job_move",
                    AsyncMock(return_value=(200, {"final_bytes": 52}, True)),
                ),
            ):
                with self.assertRaisesRegex(
                    RuntimeError, "simulated catalog commit failure"
                ):
                    await api_uploads._handle_dedup_image_completion(
                        self.request, payload, avatar_job
                    )
            async with self.sessions() as session:
                self.assertEqual(
                    (await session.get(account.Account, user_id)).avatar_url,
                    "local.webp",
                )
                self.assertEqual(
                    (await session.get(catalog.UploadJob, avatar_job)).status, "created"
                )
            with (
                patch.object(api_uploads.catalog, "AsyncSessionLocal", self.sessions),
                patch.object(api_uploads.account, "AsyncSessionLocal", self.sessions),
                patch.object(
                    api_uploads.tools,
                    "storage_job_move",
                    AsyncMock(return_value=(200, {"final_bytes": 52}, True)),
                ),
            ):
                result = await api_uploads._handle_dedup_image_completion(
                    self.request, payload, avatar_job
                )
            self.assertEqual(result.status_code, 200)
            async with self.sessions() as session:
                self.assertEqual(
                    (await session.get(catalog.UploadJob, avatar_job)).status,
                    "completed",
                )
        finally:
            async with self.sessions() as session:
                await session.execute(
                    delete(catalog.UploadJob).where(catalog.UploadJob.id == avatar_job)
                )
                await session.execute(
                    delete(account.Account).where(account.Account.id == user_id)
                )
                await session.commit()

    async def test_image_move_conflict_marks_job_failed_and_removes_empty_stub(
        self,
    ) -> None:
        image_job = uuid.uuid4().hex
        async with self.sessions() as session:
            resource = catalog.Resource(
                type="screenshot",
                sort_order=0,
                url="",
                owner_type="mods",
                owner_id=self.mod_id,
            )
            session.add(resource)
            await session.flush()
            resource_id = resource.id
            session.add(
                catalog.UploadJob(
                    id=image_job,
                    kind="resource_image",
                    status="created",
                    transfer_url="https://example.invalid/upload",
                    ws_url="",
                    owner_type="resource",
                    owner_id=self.mod_id,
                    mode="create",
                    resource_id=resource_id,
                )
            )
            await session.commit()
        payload = {
            "storage_layout": "dedup-v1",
            "status": "success",
            "storage_type": "resource",
            "callback_action": "resource_add",
            "callback_context": {"resource_id": resource_id},
            "target_path": f"mods/{self.mod_id}/{resource_id}.webp",
        }
        try:
            with (
                patch.object(api_uploads.catalog, "AsyncSessionLocal", self.sessions),
                patch.object(
                    api_uploads.tools,
                    "storage_job_move",
                    AsyncMock(return_value=(409, {}, False)),
                ),
            ):
                result = await api_uploads._handle_dedup_image_completion(
                    self.request, payload, image_job
                )
            self.assertEqual(result.status_code, 200)
            self.assertNotIn("retry-after", result.headers)
            async with self.sessions() as session:
                self.assertEqual(
                    (await session.get(catalog.UploadJob, image_job)).status, "failed"
                )
                self.assertIsNone(await session.get(catalog.Resource, resource_id))
        finally:
            async with self.sessions() as session:
                await session.execute(
                    delete(catalog.UploadJob).where(catalog.UploadJob.id == image_job)
                )
                await session.execute(
                    delete(catalog.Resource).where(catalog.Resource.id == resource_id)
                )
                await session.commit()
