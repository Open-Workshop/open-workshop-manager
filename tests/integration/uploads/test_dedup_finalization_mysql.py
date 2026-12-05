"""Opt-in transaction tests against a dedicated local MySQL database.

Set OW_MANAGER_UPLOAD_TEST_DATABASE_URL to a loopback MySQL URL whose database
name ends in ``_test``. The tests create the three required tables if absent
and delete only rows they insert; never point them at real catalog data.
"""

from __future__ import annotations

import asyncio
import os
import unittest
import uuid
from unittest.mock import AsyncMock, patch

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.engine import make_url
from starlette.requests import Request

from open_workshop_manager.sql_logic import sql_catalog as catalog
from open_workshop_manager.uploads import api_uploads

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
                        catalog.UploadJob.__table__,
                    ],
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
                size=0,
                condition=1,
                public=0,
                source="local",
                downloads=0,
                game=game.id,
            )
            session.add(mod)
            await session.flush()
            self.mod_id = mod.id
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
                )
            )
            await session.commit()
        self.payload = {
            "job_id": self.job_id,
            "mod_id": self.mod_id,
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
            for model, key in (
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
            return 200, {"final_bytes": 321, "unpacked_bytes": 654}, True

        publish = AsyncMock()
        with (
            patch.object(api_uploads.catalog, "AsyncSessionLocal", self.sessions),
            patch.object(api_uploads.tools, "storage_job_move", side_effect=move),
            patch.object(api_uploads.mod_events, "publish_mod_event", publish),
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
        self.assertEqual(await self.snapshot(), ("completed", 0, 1))
        self.assertEqual(publish.await_count, 1)

    async def test_preflight_waits_for_in_progress_finalization(self) -> None:
        move = AsyncMock()
        publish = AsyncMock()
        with (
            patch.object(api_uploads.catalog, "AsyncSessionLocal", self.sessions),
            patch.object(api_uploads.tools, "storage_job_move", move),
            patch.object(api_uploads.mod_events, "publish_mod_event", publish),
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
        publish.assert_not_awaited()

    async def test_commit_failure_rolls_back_both_job_and_catalog(self) -> None:
        class FailCommitSession(AsyncSession):
            async def commit(self):
                raise RuntimeError("simulated commit failure")

        failing_sessions = async_sessionmaker(
            self.engine, class_=FailCommitSession, expire_on_commit=False
        )
        publish = AsyncMock()
        with (
            patch.object(api_uploads.catalog, "AsyncSessionLocal", failing_sessions),
            patch.object(
                api_uploads.tools,
                "storage_job_move",
                AsyncMock(
                    return_value=(
                        200,
                        {"final_bytes": 321, "unpacked_bytes": 654},
                        True,
                    )
                ),
            ),
            patch.object(api_uploads.mod_events, "publish_mod_event", publish),
        ):
            with self.assertRaisesRegex(RuntimeError, "simulated commit failure"):
                await api_uploads._handle_archive_completion(
                    self.request, self.payload, self.job_id
                )
        self.assertEqual(await self.snapshot(), ("created", 1, 0))
        publish.assert_not_awaited()
