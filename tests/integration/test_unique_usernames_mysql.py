"""OAuth username collisions, exercised against a disposable local MySQL."""

from __future__ import annotations

import asyncio
import datetime
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy import inspect, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.requests import Request
from starlette.responses import Response

from open_workshop_manager import standarts
from open_workshop_manager.api_models import ProfilePatch
from open_workshop_manager.social import api_profile, api_session, profile_deletion
from open_workshop_manager.social.usernames import create_provider_account
from open_workshop_manager.sql_logic import sql_account as account
from open_workshop_manager.sql_logic import sql_catalog as catalog
from scripts.ensure_unique_usernames import check_and_install

MYSQL_URL = os.environ.get("OW_USERNAME_TEST_MYSQL_URL")


@unittest.skipUnless(MYSQL_URL, "requires an empty local ow_test_ MySQL database")
class OAuthUsernameMySQLTests(unittest.IsolatedAsyncioTestCase):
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
            existing = await conn.run_sync(lambda sync: inspect(sync).get_table_names())
            if existing:
                self.fail("test database must be empty")
            await conn.run_sync(account.RightsSet.__table__.create)
            await conn.run_sync(account.Account.__table__.create)
            await conn.run_sync(account.Session.__table__.create)
            await conn.run_sync(account.ProfileDeletion.__table__.create)
            await conn.run_sync(account.blocked_account_creation.create)
            await conn.run_sync(catalog.UploadJob.__table__.create)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)

    async def asyncTearDown(self):
        async with self.engine.begin() as conn:
            await conn.run_sync(catalog.UploadJob.__table__.drop)
            await conn.run_sync(account.blocked_account_creation.drop)
            await conn.run_sync(account.ProfileDeletion.__table__.drop)
            await conn.run_sync(account.Session.__table__.drop)
            await conn.run_sync(account.Account.__table__.drop)
            await conn.run_sync(account.RightsSet.__table__.drop)
        await self.engine.dispose()

    async def test_delete_multiple_accounts_with_unique_index(self):
        async with self.sessions.begin() as session:
            session.add_all(
                [
                    account.Account(
                        id=7,
                        username="First",
                        registration_date=datetime.datetime.now(),
                        avatar_url="",
                    ),
                    account.Account(
                        id=8,
                        username="Second",
                        registration_date=datetime.datetime.now(),
                        avatar_url="local.webp",
                    ),
                ]
            )
        request = SimpleNamespace(url="http://local.test/profiles")
        access = SimpleNamespace(authenticated=True, delete=SimpleNamespace(value=True))
        storage = AsyncMock(return_value=True)
        with (
            patch.object(account, "AsyncSessionLocal", self.sessions),
            patch.object(
                api_profile.tools, "access_profile", AsyncMock(return_value=access)
            ),
            patch.object(api_profile.tools, "storage_file_delete", storage),
        ):
            self.assertEqual(
                (await api_profile.delete_profile(request, 7)).status_code, 202
            )
            self.assertEqual(
                (await api_profile.delete_profile(request, 8)).status_code, 202
            )
            storage.assert_not_awaited()
            with patch.object(
                profile_deletion.settings,
                "profile_deletion_retry_seconds",
                return_value=5,
            ):
                self.assertTrue(await profile_deletion.process_one())
                self.assertTrue(await profile_deletion.process_one())
        async with self.sessions() as session:
            names = (
                (
                    await session.execute(
                        select(account.Account.username).order_by(account.Account.id)
                    )
                )
                .scalars()
                .all()
            )
        self.assertEqual(names, [None, None])
        storage.assert_awaited_once_with(type="avatar", path="8.webp")
        async with self.sessions.begin() as session:
            created = await create_provider_account(
                session, "First", registration_date=datetime.datetime.now()
            )
            self.assertEqual(created.username, "First")

    async def test_deleted_profile_response_has_no_literal_none_name(self):
        async with self.sessions.begin() as session:
            session.add(
                account.Account(
                    id=7, username=None, registration_date=datetime.datetime.now()
                )
            )
        async with self.sessions() as session:
            row = await session.get(account.Account, 7)
            with patch.object(
                api_profile.reputation,
                "load_profile_content_summary",
                AsyncMock(return_value=SimpleNamespace(rating=0, votes_count=0)),
            ):
                payload = await api_profile._profile_general_payload(
                    session, row, datetime.datetime.now()
                )
        self.assertEqual(payload.username, "")

    async def test_database_rejection_does_not_delete_avatar(self):
        async with self.sessions.begin() as session:
            session.add(
                account.Account(
                    id=8,
                    username="Second",
                    registration_date=datetime.datetime.now(),
                    avatar_url="local.webp",
                )
            )
        async with self.engine.begin() as conn:
            await conn.execute(
                text(
                    "ALTER TABLE accounts ADD CONSTRAINT reject_null_username CHECK (username IS NOT NULL)"
                )
            )
        request = SimpleNamespace(url="http://local.test/profiles")
        access = SimpleNamespace(authenticated=True, delete=SimpleNamespace(value=True))
        storage = AsyncMock(return_value=True)
        with (
            patch.object(account, "AsyncSessionLocal", self.sessions),
            patch.object(
                api_profile.tools, "access_profile", AsyncMock(return_value=access)
            ),
            patch.object(api_profile.tools, "storage_file_delete", storage),
        ):
            with self.assertRaises(DBAPIError):
                await api_profile.delete_profile(request, 8)
        storage.assert_not_awaited()
        async with self.sessions() as session:
            self.assertEqual((await session.get(account.Account, 8)).username, "Second")

    async def test_storage_failure_keeps_profile_hidden_and_retryable(self):
        async with self.sessions.begin() as session:
            session.add(
                account.Account(
                    id=8,
                    username="Second",
                    registration_date=datetime.datetime.now(),
                    avatar_url="local.webp",
                    google_id="provider",
                )
            )
            session.add(account.Session(id=1, owner_id=8, broken=None))
        request = SimpleNamespace(url="http://local.test/profiles")
        access = SimpleNamespace(authenticated=True, delete=SimpleNamespace(value=True))
        with (
            patch.object(account, "AsyncSessionLocal", self.sessions),
            patch.object(
                api_profile.tools, "access_profile", AsyncMock(return_value=access)
            ),
            patch.object(
                api_profile.tools, "storage_file_delete", AsyncMock(return_value=False)
            ),
            patch.object(
                profile_deletion.settings,
                "profile_deletion_retry_seconds",
                return_value=5,
            ),
        ):
            self.assertEqual(
                (await api_profile.delete_profile(request, 8)).status_code, 202
            )
            self.assertTrue(await profile_deletion.process_one())
        async with self.sessions() as session:
            row = await session.get(account.Account, 8)
            self.assertEqual(
                (row.username, row.avatar_url, row.google_id), (None, "", "provider")
            )
            self.assertEqual(
                (await session.get(account.Session, 1)).broken, "account deleted"
            )
            self.assertIsNotNone(await session.get(account.ProfileDeletion, 8))
            self.assertEqual(
                (await session.execute(select(account.blocked_account_creation))).all(),
                [],
            )

    async def test_schema_upgrade_preserves_collation_and_real_name_uniqueness(self):
        async with self.engine.begin() as conn:
            await conn.execute(
                text(
                    "ALTER TABLE accounts MODIFY COLUMN username VARCHAR(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL"
                )
            )
        async with self.engine.connect() as conn:
            with self.assertRaisesRegex(
                RuntimeError, "accounts.username schema is not ready"
            ):
                await account.validate_username_schema(conn)
        self.assertEqual(await check_and_install(self.engine, apply=False), 0)
        async with self.engine.connect() as conn:
            column = (
                await conn.execute(
                    text(
                        "SELECT IS_NULLABLE, COLLATION_NAME FROM information_schema.columns WHERE table_schema=DATABASE() AND table_name='accounts' AND column_name='username'"
                    )
                )
            ).one()
        self.assertEqual(tuple(column), ("NO", "utf8mb4_bin"))
        self.assertEqual(await check_and_install(self.engine, apply=True), 0)
        self.assertEqual(await check_and_install(self.engine, apply=True), 0)
        async with self.engine.connect() as conn:
            await account.validate_username_schema(conn)
        async with self.engine.begin() as conn:
            column = (
                await conn.execute(
                    text(
                        "SELECT IS_NULLABLE, COLLATION_NAME FROM information_schema.columns WHERE table_schema=DATABASE() AND table_name='accounts' AND column_name='username'"
                    )
                )
            ).one()
        self.assertEqual(tuple(column), ("YES", "utf8mb4_bin"))
        async with self.sessions.begin() as session:
            session.add_all(
                [
                    account.Account(
                        username=None, registration_date=datetime.datetime.now()
                    ),
                    account.Account(
                        username=None, registration_date=datetime.datetime.now()
                    ),
                    account.Account(
                        username="Same", registration_date=datetime.datetime.now()
                    ),
                ]
            )
        with self.assertRaises(IntegrityError):
            async with self.sessions.begin() as session:
                session.add(
                    account.Account(
                        username="Same", registration_date=datetime.datetime.now()
                    )
                )

    async def test_multiple_null_usernames_are_not_duplicate_groups(self):
        async with self.engine.begin() as conn:
            await conn.execute(
                text("ALTER TABLE accounts DROP INDEX uq_accounts_username")
            )
        async with self.engine.connect() as conn:
            with self.assertRaisesRegex(
                RuntimeError, "accounts.username schema is not ready"
            ):
                await account.validate_username_schema(conn)
        async with self.sessions.begin() as session:
            session.add_all(
                [
                    account.Account(
                        username=None, registration_date=datetime.datetime.now()
                    ),
                    account.Account(
                        username=None, registration_date=datetime.datetime.now()
                    ),
                ]
            )
        self.assertEqual(await check_and_install(self.engine, apply=True), 0)
        async with self.engine.connect() as conn:
            await account.validate_username_schema(conn)

    async def test_schema_upgrade_refuses_to_change_custom_column(self):
        async with self.engine.begin() as conn:
            await conn.execute(
                text(
                    "ALTER TABLE accounts MODIFY COLUMN username VARCHAR(128) NOT NULL COMMENT 'keep this'"
                )
            )
        self.assertEqual(await check_and_install(self.engine, apply=True), 1)
        async with self.engine.connect() as conn:
            column = (
                await conn.execute(
                    text(
                        "SELECT IS_NULLABLE, COLUMN_COMMENT FROM information_schema.columns WHERE table_schema=DATABASE() AND table_name='accounts' AND column_name='username'"
                    )
                )
            ).one()
        self.assertEqual(tuple(column), ("NO", "keep this"))

    async def test_yandex_login_already_used_by_another_account(self):
        async with self.sessions.begin() as session:
            session.add(
                account.Account(
                    username="SameName", registration_date=datetime.datetime.now()
                )
            )
        request = Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/oauth/yandex/callback",
                "headers": [(b"cookie", b"yandexOAuthState=state")],
            }
        )
        provider_user = SimpleNamespace(
            id=77, login="samename", is_avatar_empty=True, default_avatar_id=None
        )
        provider = SimpleNamespace(
            get_user_info_json=AsyncMock(return_value=provider_user)
        )
        with (
            patch.object(account, "AsyncSessionLocal", self.sessions),
            patch.object(account, "check_access", AsyncMock(return_value=False)),
            patch.object(
                api_session,
                "_provider_registration_blocked",
                AsyncMock(return_value=False),
            ),
            patch.object(
                api_session.yandex_oauth,
                "get_token_from_code",
                AsyncMock(return_value=SimpleNamespace(access_token="provider-token")),
            ),
            patch.object(api_session, "AsyncYandexID", return_value=provider),
        ):
            await api_session._oauth_yandex_callback(
                request, Response(), "code", "state", None
            )
        async with self.sessions() as session:
            names = (
                (
                    await session.execute(
                        select(account.Account.username).order_by(account.Account.id)
                    )
                )
                .scalars()
                .all()
            )
        self.assertEqual(len(names), 2)
        self.assertNotEqual(names[0].lower(), names[1].lower())

    async def test_parallel_oauth_registrations_with_same_name_both_succeed(self):
        request = Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/oauth/yandex/callback",
                "headers": [(b"cookie", b"yandexOAuthState=state")],
            }
        )

        async def token(code, **_kwargs):
            return SimpleNamespace(access_token=code)

        def provider(oauth_token):
            info = SimpleNamespace(
                id=int(oauth_token),
                login="Shared",
                is_avatar_empty=True,
                default_avatar_id=None,
            )
            return SimpleNamespace(get_user_info_json=AsyncMock(return_value=info))

        allocate = api_session.create_provider_account
        ready = asyncio.Event()
        arrived = 0

        async def synchronized_allocate(*args, **kwargs):
            nonlocal arrived
            arrived += 1
            if arrived == 2:
                ready.set()
            await asyncio.wait_for(ready.wait(), 5)
            return await allocate(*args, **kwargs)

        with (
            patch.object(account, "AsyncSessionLocal", self.sessions),
            patch.object(account, "check_access", AsyncMock(return_value=False)),
            patch.object(
                api_session,
                "_provider_registration_blocked",
                AsyncMock(return_value=False),
            ),
            patch.object(
                api_session.yandex_oauth, "get_token_from_code", side_effect=token
            ),
            patch.object(api_session, "AsyncYandexID", side_effect=provider),
            patch.object(
                api_session,
                "create_provider_account",
                side_effect=synchronized_allocate,
            ),
        ):
            await asyncio.wait_for(
                asyncio.gather(
                    *(
                        api_session._oauth_yandex_callback(
                            request, Response(), str(i), "state", None
                        )
                        for i in (101, 102)
                    )
                ),
                10,
            )
        async with self.sessions() as session:
            rows = (
                await session.execute(
                    select(account.Account.username, account.Account.yandex_id)
                )
            ).all()
        self.assertEqual({row.yandex_id for row in rows}, {101, 102})
        self.assertEqual(len({row.username.casefold() for row in rows}), 2)

    async def test_parallel_profile_renames_do_not_create_duplicate(self):
        async with self.sessions.begin() as session:
            session.add_all(
                [
                    account.Account(
                        id=1,
                        username="First",
                        registration_date=datetime.datetime.now(),
                    ),
                    account.Account(
                        id=2,
                        username="Second",
                        registration_date=datetime.datetime.now(),
                    ),
                ]
            )
        ready = asyncio.Event()
        arrived = 0

        class GateSession:
            def __init__(self):
                self.inner = self_sessions()

            async def __aenter__(self):
                await self.inner.__aenter__()
                return self

            async def __aexit__(self, *args):
                return await self.inner.__aexit__(*args)

            def __getattr__(self, name):
                return getattr(self.inner, name)

            async def execute(self, statement, *args, **kwargs):
                nonlocal arrived
                result = await self.inner.execute(statement, *args, **kwargs)
                if "accounts.username" in str(statement) and "accounts.id !=" in str(
                    statement
                ):
                    arrived += 1
                    if arrived == 2:
                        ready.set()
                    await asyncio.wait_for(ready.wait(), 5)
                return result

        self_sessions = self.sessions
        request = SimpleNamespace(url="http://local.test/")
        rights = SimpleNamespace(
            authenticated=True,
            edit=SimpleNamespace(nickname=SimpleNamespace(value=True)),
        )
        with (
            patch.object(account, "AsyncSessionLocal", GateSession),
            patch.object(
                api_profile.tools, "access_profile", AsyncMock(return_value=rights)
            ),
            patch.object(
                api_profile, "_profile_general_payload", AsyncMock(return_value="ok")
            ),
        ):
            results = await asyncio.wait_for(
                asyncio.gather(
                    *(
                        api_profile.patch_profile(
                            request, user_id, ProfilePatch(username="Shared")
                        )
                        for user_id in (1, 2)
                    ),
                    return_exceptions=True,
                ),
                10,
            )
        self.assertEqual(results.count("ok"), 1)
        self.assertEqual(
            sum(isinstance(item, standarts.ConflictError) for item in results),
            1,
            results,
        )
        async with self.sessions() as session:
            names = (
                (await session.execute(select(account.Account.username)))
                .scalars()
                .all()
            )
        self.assertEqual(sum(name == "Shared" for name in names), 1)

    async def test_migration_refuses_duplicates_and_does_not_change_accounts(self):
        async with self.engine.begin() as conn:
            await conn.execute(
                text("ALTER TABLE accounts DROP INDEX uq_accounts_username")
            )
            await conn.execute(
                text(
                    "ALTER TABLE accounts MODIFY COLUMN username VARCHAR(128) NOT NULL"
                )
            )
        async with self.sessions.begin() as session:
            session.add_all(
                [
                    account.Account(
                        username="Same", registration_date=datetime.datetime.now()
                    ),
                    account.Account(
                        username="same", registration_date=datetime.datetime.now()
                    ),
                ]
            )
        self.assertEqual(await check_and_install(self.engine, apply=True), 1)
        async with self.engine.begin() as conn:
            nullable = (
                await conn.execute(
                    text(
                        "SELECT IS_NULLABLE FROM information_schema.columns WHERE table_schema=DATABASE() AND table_name='accounts' AND column_name='username'"
                    )
                )
            ).scalar_one()
            self.assertEqual(nullable, "NO")
            self.assertEqual(
                (
                    await conn.execute(text("SELECT COUNT(*) FROM accounts"))
                ).scalar_one(),
                2,
            )
            await conn.execute(
                text("DELETE FROM accounts WHERE username = 'same' LIMIT 1")
            )
        self.assertEqual(await check_and_install(self.engine, apply=False), 0)
        self.assertEqual(await check_and_install(self.engine, apply=True), 0)
        self.assertEqual(await check_and_install(self.engine, apply=True), 0)

    async def test_long_google_name_collision_keeps_length_limit(self):
        preferred = "A" * 128
        async with self.sessions.begin() as session:
            session.add(
                account.Account(
                    username=preferred, registration_date=datetime.datetime.now()
                )
            )
        async with self.sessions.begin() as session:
            created = await create_provider_account(
                session,
                preferred,
                google_id="google-test",
                registration_date=datetime.datetime.now(),
            )
            self.assertEqual(len(created.username), 128)
            self.assertNotEqual(created.username, preferred)
        async with self.sessions() as session:
            self.assertEqual(
                len((await session.execute(select(account.Account.id))).all()), 2
            )

    async def test_migration_rejects_alternative_unique_index_name(self):
        async with self.engine.begin() as conn:
            await conn.execute(
                text("ALTER TABLE accounts DROP INDEX uq_accounts_username")
            )
            await conn.execute(
                text("CREATE UNIQUE INDEX other_username_idx ON accounts (username)")
            )
        self.assertEqual(await check_and_install(self.engine, apply=True), 1)
