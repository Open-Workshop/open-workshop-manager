"""Concurrent profile cleanup against an isolated local MySQL database."""

import asyncio
import datetime
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy import inspect, select, update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from starlette.requests import Request
from starlette.responses import Response

from open_workshop_manager import standarts
from open_workshop_manager.api_models import ProfilePatch, UploadCreate
from open_workshop_manager.social import api_profile, api_session, profile_deletion
from open_workshop_manager.sql_logic import sql_account as account
from open_workshop_manager.sql_logic import sql_catalog as catalog
from open_workshop_manager.uploads import api_uploads, provider_avatar

MYSQL_URL = os.environ.get("OW_USERNAME_TEST_MYSQL_URL")


@unittest.skipUnless(MYSQL_URL, "requires an empty local ow_test_ MySQL database")
class ProfileDeletionMySQLTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        url = make_url(MYSQL_URL)
        if (
            url.drivername != "mysql+aiomysql"
            or url.host not in {"localhost", "127.0.0.1", "::1"}
            or not (url.database or "").startswith("ow_test_")
        ):
            self.fail("test requires a local, explicitly named ow_test_ database")
        self.engine = create_async_engine(url, isolation_level="REPEATABLE READ")
        async with self.engine.begin() as conn:
            if await conn.run_sync(lambda c: inspect(c).get_table_names()):
                self.fail("test database must be empty")
            for table in (
                account.RightsSet.__table__,
                account.Account.__table__,
                account.Session.__table__,
                account.ProfileDeletion.__table__,
                account.blocked_account_creation,
                catalog.UploadJob.__table__,
                catalog.ProviderAvatarImport.__table__,
            ):
                await conn.run_sync(table.create)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.sessions.begin() as session:
            session.add(
                account.Account(
                    id=8,
                    username="Active",
                    registration_date=datetime.datetime.now(),
                    avatar_url="local.png",
                    yandex_id=77,
                )
            )
            session.add(account.Session(id=1, owner_id=8, broken=None))
        self.request = Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/profiles/8",
                "headers": [],
                "query_string": b"",
                "server": ("localhost", 80),
                "scheme": "http",
            }
        )
        self.storage = AsyncMock(return_value=True)
        self.access = SimpleNamespace(
            authenticated=True, delete=SimpleNamespace(value=True)
        )

    async def asyncTearDown(self):
        async with self.engine.begin() as conn:
            for table in (
                catalog.ProviderAvatarImport.__table__,
                catalog.UploadJob.__table__,
                account.blocked_account_creation,
                account.ProfileDeletion.__table__,
                account.Session.__table__,
                account.Account.__table__,
                account.RightsSet.__table__,
            ):
                await conn.run_sync(table.drop)
        await self.engine.dispose()

    async def initiate(self):
        with (
            patch.object(account, "AsyncSessionLocal", self.sessions),
            patch.object(
                api_profile.tools, "access_profile", AsyncMock(return_value=self.access)
            ),
        ):
            return await api_profile.delete_profile(self.request, 8)

    async def process(self, sessions=None):
        with (
            patch.object(account, "AsyncSessionLocal", sessions or self.sessions),
            patch.object(
                profile_deletion.settings,
                "profile_deletion_retry_seconds",
                return_value=5,
            ),
            patch.object(profile_deletion.tools, "storage_file_delete", self.storage),
        ):
            return await profile_deletion.process_one()

    async def retry_now(self):
        async with self.sessions.begin() as session:
            await session.execute(update(account.ProfileDeletion).values(retry_at=None))

    async def test_commit_failure_after_storage_keeps_hidden_profile_retryable(self):
        self.assertEqual((await self.initiate()).status_code, 202)

        class FailCommit(AsyncSession):
            async def commit(self):
                raise RuntimeError("simulated commit failure")

        failing = async_sessionmaker(
            self.engine, class_=FailCommit, expire_on_commit=False
        )
        with self.assertRaisesRegex(RuntimeError, "simulated commit failure"):
            await self.process(failing)
        async with self.sessions() as session:
            user = await session.get(account.Account, 8)
            self.assertEqual(
                (user.username, user.avatar_url, user.yandex_id), (None, "", 77)
            )
            self.assertEqual(
                (await session.get(account.Session, 1)).broken, "account deleted"
            )
            self.assertIsNotNone(await session.get(account.ProfileDeletion, 8))
        self.assertTrue(await self.process())
        self.assertEqual(self.storage.await_count, 2)
        async with self.sessions() as session:
            self.assertIsNone(await session.get(account.ProfileDeletion, 8))
            self.assertIsNone((await session.get(account.Account, 8)).yandex_id)
            self.assertEqual(
                len(
                    (
                        await session.execute(select(account.blocked_account_creation))
                    ).all()
                ),
                1,
            )

    async def test_concurrent_workers_do_not_delete_same_avatar_twice(self):
        await self.initiate()
        entered, release = asyncio.Event(), asyncio.Event()

        async def delete_file(**_kwargs):
            entered.set()
            await release.wait()
            return True

        self.storage.side_effect = delete_file
        with (
            patch.object(account, "AsyncSessionLocal", self.sessions),
            patch.object(
                profile_deletion.settings,
                "profile_deletion_retry_seconds",
                return_value=5,
            ),
            patch.object(profile_deletion.tools, "storage_file_delete", self.storage),
        ):
            first = asyncio.create_task(profile_deletion.process_one())
            await asyncio.wait_for(entered.wait(), 5)
            self.assertFalse(await asyncio.wait_for(profile_deletion.process_one(), 5))
            release.set()
            self.assertTrue(await asyncio.wait_for(first, 5))
        self.storage.assert_awaited_once_with(type="avatar", path="8.png")

    async def test_login_waiting_on_deletion_cannot_issue_session(self):
        async def create_session():
            async with self.sessions() as session:
                return await account.gen_session(user_id=8, session=session)

        async with self.sessions.begin() as session:
            user = await session.get(account.Account, 8, with_for_update=True)
            user.username = None
            pending = asyncio.create_task(create_session())
            await asyncio.sleep(0.1)
            self.assertFalse(pending.done())
        with self.assertRaises(standarts.UnauthorizedError):
            await asyncio.wait_for(pending, 5)

    async def test_stale_access_cannot_restore_hidden_profile(self):
        await self.initiate()
        with (
            patch.object(account, "AsyncSessionLocal", self.sessions),
            patch.object(
                api_profile.tools, "access_profile", AsyncMock(return_value=self.access)
            ),
        ):
            with self.assertRaises(standarts.ConflictError):
                await api_profile.patch_profile(
                    self.request, 8, ProfilePatch(username="Restored")
                )
        async with self.sessions() as session:
            self.assertIsNone((await session.get(account.Account, 8)).username)

    async def test_hidden_profile_does_not_expose_private_fields(self):
        await self.initiate()
        stale = SimpleNamespace(authenticated=True, owner_id=8)
        with (
            patch.object(account, "AsyncSessionLocal", self.sessions),
            patch.object(
                api_profile.tools, "access_profile", AsyncMock(return_value=stale)
            ),
        ):
            with self.assertRaises(standarts.StandardAPIError) as raised:
                await api_profile.get_profile(self.request, 8, include=["private"])
        self.assertEqual(raised.exception.problem.code, "PROFILE_NOT_FOUND")

    async def test_pending_avatar_completion_cannot_restore_hidden_profile(self):
        async with self.sessions.begin() as session:
            session.add(
                catalog.UploadJob(
                    id="avatar",
                    kind="profile_avatar",
                    status="created",
                    transfer_url="x",
                    ws_url="x",
                    owner_type="profile",
                    owner_id=8,
                    mode="replace",
                )
            )
        await self.initiate()
        self.assertTrue(await self.process())
        self.storage.assert_not_awaited()
        payload = {
            "status": "success",
            "storage_type": "avatar",
            "callback_action": "avatar_set",
            "callback_context": {"user_id": 8},
            "target_path": "8.webp",
        }
        with (
            patch.object(account, "AsyncSessionLocal", self.sessions),
            patch.object(catalog, "AsyncSessionLocal", self.sessions),
            patch.object(
                api_uploads.tools,
                "storage_job_move",
                AsyncMock(return_value=(200, {"final_bytes": 52}, True)),
            ),
        ):
            result = await api_uploads._handle_dedup_image_completion(
                self.request, payload, "avatar"
            )
        self.assertEqual(result.status_code, 202)
        async with self.sessions() as session:
            self.assertEqual(
                (await session.get(catalog.UploadJob, "avatar")).status, "failed"
            )
            self.assertEqual((await session.get(account.Account, 8)).avatar_url, "")
        await self.retry_now()
        self.assertTrue(await self.process())
        self.assertEqual(
            {call.kwargs["path"] for call in self.storage.await_args_list},
            {"8.png", "8.webp"},
        )

    async def test_provider_avatar_retry_does_not_restart_for_hidden_profile(self):
        now = datetime.datetime.now()
        async with self.sessions.begin() as session:
            session.add(
                catalog.UploadJob(
                    id="avatar",
                    kind="profile_avatar",
                    status="created",
                    transfer_url="x",
                    ws_url="x",
                    owner_type="profile",
                    owner_id=8,
                    mode="provider",
                )
            )
            await session.flush()
            session.add(
                catalog.ProviderAvatarImport(
                    id="import",
                    job_id="avatar",
                    user_id=8,
                    source_url="https://avatars.yandex.net/example",
                    max_bytes=1024,
                    reset_pending=True,
                    created_at=now,
                    next_attempt_at=now,
                )
            )
        await self.initiate()
        item = provider_avatar._Import(
            "import", "avatar", 8, "https://avatars.yandex.net/example", 1024, True
        )
        with patch.object(catalog, "AsyncSessionLocal", self.sessions):
            await provider_avatar._rotate(item)
        async with self.sessions() as session:
            self.assertEqual(
                (await session.get(catalog.UploadJob, "avatar")).status, "failed"
            )
            self.assertIsNone(await session.get(catalog.ProviderAvatarImport, "import"))
        self.assertTrue(await self.process())
        self.assertEqual(
            {call.kwargs["path"] for call in self.storage.await_args_list},
            {"8.png", "8.webp"},
        )

    async def test_hidden_profile_cannot_start_avatar_upload_or_oauth_session(self):
        await self.initiate()
        with (
            patch.object(catalog, "AsyncSessionLocal", self.sessions),
            patch.object(api_uploads, "_require_profile_avatar_access", AsyncMock()),
            patch.object(
                api_uploads.tools, "create_transfer_jwt", return_value="token"
            ),
            patch.object(
                api_uploads.config, "transfer_jwt_ttl_seconds", return_value=300
            ),
            patch.object(api_uploads.config, "TRANSFER_JWT_SECRET", "test-secret"),
            patch.object(api_uploads.config, "STORAGE_URL", "https://storage.example"),
        ):
            with self.assertRaises(standarts.ConflictError):
                await api_uploads.create_upload(
                    Response(),
                    self.request,
                    UploadCreate(
                        kind="profile_avatar",
                        owner_type="profile",
                        owner_id=8,
                        mode="create",
                    ),
                )
        with (
            patch.object(catalog, "AsyncSessionLocal", self.sessions),
            patch.object(
                provider_avatar.config, "provider_avatar_max_bytes", return_value=1024
            ),
        ):
            self.assertFalse(
                await provider_avatar.enqueue(8, "https://avatars.yandex.net/example")
            )
        provider = SimpleNamespace(
            get_user_info_json=AsyncMock(
                return_value=SimpleNamespace(
                    id=77, login="active", is_avatar_empty=True, default_avatar_id=None
                )
            )
        )
        oauth_request = Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/oauth/yandex/callback",
                "headers": [(b"cookie", b"yandexOAuthState=state")],
                "query_string": b"",
                "server": ("localhost", 80),
                "scheme": "http",
            }
        )
        with (
            patch.object(account, "AsyncSessionLocal", self.sessions),
            patch.object(
                api_session.yandex_oauth,
                "get_token_from_code",
                AsyncMock(return_value=SimpleNamespace(access_token="token")),
            ),
            patch.object(api_session, "AsyncYandexID", return_value=provider),
        ):
            with self.assertRaises(standarts.UnauthorizedError):
                await api_session._oauth_yandex_callback(
                    oauth_request, Response(), "code", "state", None
                )
