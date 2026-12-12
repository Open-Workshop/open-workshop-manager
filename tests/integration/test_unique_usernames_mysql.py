"""OAuth username collisions, exercised against a disposable local MySQL."""

from __future__ import annotations

import asyncio
import datetime
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy import inspect, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.requests import Request
from starlette.responses import Response

from open_workshop_manager import standarts
from open_workshop_manager.api_models import ProfilePatch
from open_workshop_manager.social import api_profile, api_session
from open_workshop_manager.social.usernames import create_provider_account
from open_workshop_manager.sql_logic import sql_account as account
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
            await conn.run_sync(account.Account.__table__.create)
            await conn.run_sync(account.Session.__table__.create)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)

    async def asyncTearDown(self):
        async with self.engine.begin() as conn:
            await conn.run_sync(account.Session.__table__.drop)
            await conn.run_sync(account.Account.__table__.drop)
        await self.engine.dispose()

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
