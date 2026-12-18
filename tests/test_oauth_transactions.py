"""OAuth linking must commit together with the resulting login session."""

import datetime
import os
import unittest
from contextlib import asynccontextmanager, nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import Response
from sqlalchemy import event, inspect, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.requests import Request

from open_workshop_manager.social import api_session
from open_workshop_manager.sql_logic import sql_account as account


class _JsonResponse:
    def __init__(self, value):
        self.value = value
        self.status = 200

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def json(self):
        return self.value


class _GoogleNetwork:
    def post(self, *_args, **_kwargs):
        return _JsonResponse({"access_token": "provider-token"})

    def get(self, *_args, **_kwargs):
        return _JsonResponse({"id": "google-test", "picture": "https://example.test/avatar.png"})


@asynccontextmanager
async def _google_network(**_kwargs):
    yield _GoogleNetwork()


class _YandexUser:
    def __init__(self, **_kwargs):
        pass

    async def get_user_info_json(self):
        return SimpleNamespace(
            id=12345, login="provider-user", is_avatar_empty=False,
            default_avatar_id="avatar-id",
        )


class OAuthTransactionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        mysql_url = os.environ.get("OW_TRANSACTION_TEST_MYSQL_URL")
        if mysql_url:
            parsed = make_url(mysql_url)
            if (parsed.drivername != "mysql+aiomysql" or parsed.host != "localhost"
                    or parsed.database != "ow_test_txn_atomicity"
                    or parsed.query.get("unix_socket") != "/var/run/mysqld/mysqld.sock"):
                self.fail("MySQL tests require the local isolated ow_test_txn_atomicity database")
        self.mysql = bool(mysql_url)
        self.engine = create_async_engine(mysql_url or "sqlite+aiosqlite:///:memory:")
        if not self.mysql:
            @event.listens_for(self.engine.sync_engine, "connect")
            def disable_legacy_transactions(dbapi_connection, _connection_record):
                dbapi_connection.isolation_level = None

            @event.listens_for(self.engine.sync_engine, "begin")
            def begin_transaction(connection):
                connection.exec_driver_sql("BEGIN")

        self.tables = [account.RightsSet.__table__, account.Account.__table__,
                       account.Session.__table__, account.blocked_account_creation]
        async with self.engine.begin() as conn:
            if self.mysql and await conn.run_sync(lambda sync: inspect(sync).get_table_names()):
                self.fail("MySQL test database must be empty")
            await conn.run_sync(lambda sync: account.Base.metadata.create_all(
                sync, tables=self.tables,
            ))
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.sessions.begin() as session:
            session.add(account.Account(id=42, username="owner", registration_date=datetime.datetime.now()))

    async def asyncTearDown(self):
        if self.mysql:
            async with self.engine.begin() as conn:
                await conn.run_sync(lambda sync: account.Base.metadata.drop_all(sync, tables=self.tables))
        await self.engine.dispose()

    async def _link(self, provider, fail):
        cookies = (
            "googleOAuthState=state; googleOAuthCodeVerifier=verifier"
            if provider == "google" else "yandexOAuthState=state"
        )
        request = Request({
            "type": "http", "method": "GET", "path": f"/oauth/{provider}/callback",
            "headers": [(b"cookie", cookies.encode())], "query_string": b"",
            "server": ("localhost", 80), "scheme": "http",
        })
        response = Response()
        generation = patch.object(account, "gen_session", AsyncMock(side_effect=RuntimeError("session failed"))) if fail else nullcontext()
        with (
            patch.object(account, "AsyncSessionLocal", self.sessions),
            patch.object(account, "check_access", AsyncMock(return_value={"owner_id": 42})),
            patch.object(api_session, "_google_token_data", return_value={}),
            patch.object(api_session.outbound_http, "session_scope", _google_network),
            patch.object(api_session.yandex_oauth, "get_token_from_code", AsyncMock(return_value=SimpleNamespace(access_token="provider-token"))),
            patch.object(api_session, "AsyncYandexID", _YandexUser),
            generation,
        ):
            if provider == "google":
                operation = api_session._oauth_google_callback(request, response, "code", "state")
            else:
                operation = api_session._oauth_yandex_callback(request, response, "code", "state", None)
            if fail:
                with self.assertRaisesRegex(RuntimeError, "session failed"):
                    await operation
            else:
                await operation

        async with self.sessions() as session:
            user = await session.get(account.Account, 42)
            linked = user.google_id if provider == "google" else user.yandex_id
            sessions = (await session.execute(select(account.Session))).scalars().all()
            self.assertEqual(linked, None if fail else ("google-test" if provider == "google" else 12345))
            self.assertEqual(len(sessions), 0 if fail else 1)

    async def test_google_link_and_session_commit_together(self):
        await self._link("google", False)

    async def test_google_link_rolls_back_if_session_fails(self):
        await self._link("google", True)

    async def test_yandex_link_and_session_commit_together(self):
        await self._link("yandex", False)

    async def test_yandex_link_rolls_back_if_session_fails(self):
        await self._link("yandex", True)

    async def _register(self, provider, fail):
        cookies = (b"googleOAuthState=state; googleOAuthCodeVerifier=verifier"
                   if provider == "google" else b"yandexOAuthState=state")
        request = Request({
            "type": "http", "method": "GET", "path": f"/oauth/{provider}/callback",
            "headers": [(b"cookie", cookies)],
            "query_string": b"", "server": ("localhost", 80), "scheme": "http",
        })

        async def verify_committed_avatar_owner(_url, user_id):
            async with self.sessions() as session:
                user = await session.get(account.Account, user_id)
                saved_session = await session.scalar(
                    select(account.Session.id).where(account.Session.owner_id == user_id)
                )
                self.assertIsNotNone(user)
                self.assertIsNotNone(saved_session)
            return True

        queued = AsyncMock(side_effect=verify_committed_avatar_owner)
        generation = patch.object(account, "gen_session", AsyncMock(side_effect=RuntimeError("session failed"))) if fail else nullcontext()
        with (
            patch.object(account, "AsyncSessionLocal", self.sessions),
            patch.object(account, "check_access", AsyncMock(return_value=False)),
            patch.object(api_session, "_google_token_data", return_value={}),
            patch.object(api_session.outbound_http, "session_scope", _google_network),
            patch.object(api_session.yandex_oauth, "get_token_from_code", AsyncMock(return_value=SimpleNamespace(access_token="provider-token"))),
            patch.object(api_session, "AsyncYandexID", _YandexUser),
            patch.object(api_session, "_queue_provider_avatar", queued),
            generation,
        ):
            if provider == "google":
                operation = api_session._oauth_google_callback(request, Response(), "code", "state")
            else:
                operation = api_session._oauth_yandex_callback(request, Response(), "code", "state", None)
            if fail:
                with self.assertRaisesRegex(RuntimeError, "session failed"):
                    await operation
            else:
                await operation

        async with self.sessions() as session:
            lookup = (account.Account.google_id == "google-test" if provider == "google"
                      else account.Account.yandex_id == 12345)
            user = await session.scalar(select(account.Account).where(lookup))
            saved_sessions = (await session.execute(select(account.Session))).scalars().all()
            self.assertEqual(user is not None, not fail)
            self.assertEqual(len(saved_sessions), 0 if fail else 1)
        if fail:
            queued.assert_not_awaited()
        else:
            queued.assert_awaited_once()

    async def test_google_registration_commits_before_queuing_avatar(self):
        await self._register("google", False)

    async def test_google_registration_rolls_back_if_session_fails(self):
        await self._register("google", True)

    async def test_yandex_registration_commits_before_queuing_avatar(self):
        await self._register("yandex", False)

    async def test_yandex_registration_rolls_back_if_session_fails(self):
        await self._register("yandex", True)
