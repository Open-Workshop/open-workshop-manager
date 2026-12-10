from __future__ import annotations

import asyncio
import os
import unittest
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from open_workshop_manager.sql_logic import sql_catalog as catalog
from open_workshop_manager.uploads import provider_avatar as subject
from sqlalchemy import delete, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


class _Session:
    def __init__(self, value=None):
        self.value = value
        self.added = []

    async def __aenter__(self): return self
    async def __aexit__(self, *_args): return False
    async def get(self, *_args, **_kwargs): return self.value
    def add(self, value): self.added.append(value)
    async def flush(self): pass
    async def commit(self): pass


class _Response:
    def __init__(self, status, body=None, chunks=()):
        self.status, self.body, self.chunks = status, body, chunks
        self.content = self
        self.content_length = None

    async def __aenter__(self): return self
    async def __aexit__(self, *_args): return False
    async def json(self): return self.body
    async def iter_chunked(self, _size):
        for chunk in self.chunks:
            yield chunk


class ProviderAvatarTests(unittest.IsolatedAsyncioTestCase):
    def test_only_approved_https_origins_are_allowed(self):
        self.assertTrue(subject.valid_provider_url("https://lh3.googleusercontent.com/a"))
        self.assertTrue(subject.valid_provider_url("https://avatars.yandex.net/get-yapic/a"))
        for url in ("http://avatars.yandex.net/a", "https://avatars.yandex.net.evil/a",
                    "https://user@avatars.yandex.net/a", "https://127.0.0.1/a",
                    "https://lh3.googleusercontent.com:444/a", "https://avatars.yandex.net/a#x"):
            self.assertFalse(subject.valid_provider_url(url), url)

    async def test_enqueue_stores_metadata_without_downloading(self):
        session = _Session()
        with patch.object(subject.catalog, "AsyncSessionLocal", return_value=session), \
             patch.object(subject.config, "provider_avatar_max_bytes", return_value=100), \
             patch.object(subject.outbound_http, "session_scope") as network:
            self.assertTrue(await subject.enqueue(7, "https://lh3.googleusercontent.com/avatar"))
        network.assert_not_called()
        job = next(item for item in session.added if isinstance(item, catalog.UploadJob))
        pending = next(item for item in session.added if isinstance(item, catalog.ProviderAvatarImport))
        self.assertEqual((job.id, job.owner_id, job.mode), (pending.job_id, 7, "provider"))
        self.assertEqual((pending.user_id, pending.max_bytes), (7, 100))
        self.assertNotIn("token=", job.transfer_url)

    async def _exercise(self, status, chunks=(), upload_status=202):
        item = subject._Import("import", "0123456789abcdef0123456789abcdef", 7,
                               "https://lh3.googleusercontent.com/avatar", 8)
        calls = []

        class Storage:
            def post(self, url, **kwargs):
                calls.append(("storage", url, kwargs))
                return _Response(200, {"status": status}) if url.endswith("/prepare") else _Response(upload_status)

        class External:
            def get(self, url, **kwargs):
                calls.append(("external", url, kwargs))
                return _Response(200, chunks=chunks)

        @asynccontextmanager
        async def scope(*, name, timeout):
            yield Storage() if name == "storage" else External()

        finish, rotate = AsyncMock(), AsyncMock()
        with patch.object(subject.account, "AsyncSessionLocal", return_value=_Session(SimpleNamespace(avatar_url=""))), \
             patch.object(subject.config, "STORAGE_URL", "https://public.example"), \
             patch.object(subject.config, "STORAGE_INTERNAL_URL", "http://private.example"), \
             patch.object(subject.outbound_http, "session_scope", scope), \
             patch.object(subject.config, "provider_avatar_timeout_seconds", return_value=5), \
             patch.object(subject.tools, "create_transfer_jwt", return_value="signed") as sign, \
             patch.object(subject, "_finish", finish), patch.object(subject, "_rotate", rotate):
            await subject._process(item)
        return item, calls, finish, rotate, sign

    async def test_waiting_and_stored_do_not_fetch_the_provider(self):
        for state in ("waiting", "stored", "expired"):
            item, calls, finish, rotate, _ = await self._exercise(state)
            self.assertEqual([call[0] for call in calls], ["storage"])
            if state == "stored": finish.assert_awaited_once_with(item, failed=False)
            elif state == "expired": rotate.assert_awaited_once_with(item)
            else: finish.assert_not_awaited()

    async def test_ready_reserves_first_then_uploads_bounded_bytes(self):
        item, calls, finish, _, sign = await self._exercise("ready", [b"123", b"456"])
        self.assertEqual([call[0] for call in calls], ["storage", "external", "storage"])
        self.assertEqual(calls[0][1], "http://private.example/transfer/prepare")
        self.assertEqual(calls[2][1], "http://private.example/transfer/upload")
        self.assertEqual(calls[0][2]["json"], {"size": 8})
        self.assertFalse(calls[1][2]["allow_redirects"])
        self.assertEqual(bytes(calls[2][2]["data"]), b"123456")
        self.assertNotIn("signed", calls[2][1])
        self.assertEqual(sign.call_args.args[0]["reservation_max_bytes"], 8)
        finish.assert_awaited_once_with(item, failed=False)

    async def test_oversized_provider_response_is_not_uploaded(self):
        item, calls, finish, _, _ = await self._exercise("ready", [b"123456789"])
        self.assertEqual([call[0] for call in calls], ["storage", "external"])
        finish.assert_awaited_once_with(item, failed=True)

    async def test_conflicting_upload_waits_for_safe_retirement(self):
        reset = AsyncMock()
        with patch.object(subject, "_request_reset", reset):
            item, _calls, finish, _, _ = await self._exercise("ready", [b"123"], upload_status=409)
        reset.assert_awaited_once_with(item)
        finish.assert_not_awaited()
        resetting = subject._Import(item.id, item.job_id, item.user_id, item.source_url, item.max_bytes, True)
        with patch.object(subject.tools, "storage_retire_abandoned_job", AsyncMock(side_effect=[False, True])) as retire, \
             patch.object(subject, "_rotate", AsyncMock()) as rotate, \
             patch.object(subject.outbound_http, "session_scope") as network:
            await subject._process(resetting)
            rotate.assert_not_awaited()
            await subject._process(resetting)
        self.assertEqual(retire.await_count, 2)
        rotate.assert_awaited_once_with(resetting)
        network.assert_not_called()


@unittest.skipUnless(os.environ.get("OW_MANAGER_UPLOAD_TEST_DATABASE_URL"), "dedicated local MySQL required")
class ProviderAvatarMySQLTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        url = os.environ["OW_MANAGER_UPLOAD_TEST_DATABASE_URL"]
        parsed = make_url(url)
        if parsed.drivername != "mysql+aiomysql" or parsed.host not in {"127.0.0.1", "localhost", "::1"} or not (parsed.database or "").endswith("_test"):
            self.fail("a dedicated local MySQL database ending in _test is required")
        self.engine = create_async_engine(url)
        async with self.engine.begin() as conn:
            await conn.run_sync(lambda sync: catalog.Base.metadata.create_all(sync, tables=[catalog.UploadJob.__table__, catalog.ProviderAvatarImport.__table__]))
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.sessions() as session:
            if (await session.execute(select(catalog.ProviderAvatarImport.id).limit(1))).first():
                self.fail("provider-avatar test database must not contain existing imports")
        self.user_id = 1 + uuid.uuid4().int % 2_000_000_000
        self.job_ids = set()
        self.patches = [patch.object(subject.catalog, "async_engine", self.engine),
                        patch.object(subject.catalog, "AsyncSessionLocal", self.sessions),
                        patch.object(subject.config, "provider_avatar_max_bytes", return_value=100),
                        patch.object(subject.config, "provider_avatar_retry_seconds", return_value=2)]
        for item in self.patches: item.start()

    async def asyncTearDown(self):
        async with self.sessions() as session:
            rows = (await session.execute(select(catalog.ProviderAvatarImport.job_id).where(catalog.ProviderAvatarImport.user_id == self.user_id))).scalars().all()
            self.job_ids.update(rows)
            await session.execute(delete(catalog.ProviderAvatarImport).where(catalog.ProviderAvatarImport.user_id == self.user_id))
            if self.job_ids:
                await session.execute(delete(catalog.UploadJob).where(catalog.UploadJob.id.in_(self.job_ids)))
            await session.commit()
        for item in reversed(self.patches): item.stop()
        await self.engine.dispose()

    async def test_pending_job_survives_and_expired_ticket_rotates(self):
        self.assertTrue(await subject.enqueue(self.user_id, "https://lh3.googleusercontent.com/avatar"))
        item = await subject._next()
        self.job_ids.add(item.job_id)
        self.assertIsNotNone(item)
        self.assertIsNone(await subject._next(), "retry must respect the configured interval")
        await subject._rotate(item)
        async with self.sessions() as session:
            pending = (await session.execute(select(catalog.ProviderAvatarImport))).scalar_one()
            old = await session.get(catalog.UploadJob, item.job_id)
            replacement = await session.get(catalog.UploadJob, pending.job_id)
            self.assertEqual(old.status, "failed")
            self.assertNotEqual(pending.job_id, item.job_id)
            self.assertEqual((replacement.status, replacement.owner_id), ("created", self.user_id))
            self.assertEqual(pending.source_url, item.source_url)
        again = await subject._next()
        if again is None:
            async with self.sessions() as session:
                remaining = (await session.execute(select(catalog.ProviderAvatarImport))).scalars().all()
                self.fail(f"rotated import unavailable: rows={[(row.job_id, row.next_attempt_at, subject._now()) for row in remaining]}")
        self.assertEqual(again.job_id, pending.job_id)

    async def test_only_one_manager_processes_a_provider_job(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def hold(_item):
            entered.set()
            await release.wait()
        with patch.object(subject, "_next", AsyncMock(return_value=object())), \
             patch.object(subject, "_process", side_effect=hold):
            first = asyncio.create_task(subject.process_once())
            await asyncio.wait_for(entered.wait(), 5)
            self.assertFalse(await subject.process_once())
            release.set()
            self.assertTrue(await first)
