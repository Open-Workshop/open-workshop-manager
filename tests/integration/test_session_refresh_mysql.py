"""Refresh behavior against a disposable local MySQL database."""

from __future__ import annotations

import asyncio
import datetime
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import inspect, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.requests import Request
from starlette.responses import Response

from open_workshop_manager import standarts
from open_workshop_manager.access import api_callback
from open_workshop_manager.social import api_session
from open_workshop_manager.sql_logic import sql_account as account
from scripts.ensure_refresh_lookup_index import check_and_install

MYSQL_URL = os.environ.get("OW_SESSION_TEST_MYSQL_URL")


def request(cookie: bytes) -> Request:
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/sessions/current/refresh",
            "headers": [(b"cookie", cookie)],
        }
    )


@unittest.skipUnless(MYSQL_URL, "requires an empty local ow_test_ MySQL database")
class SessionRefreshMySQLTests(unittest.IsolatedAsyncioTestCase):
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
            existing = await conn.run_sync(lambda sync: inspect(sync).get_table_names())
            if existing:
                self.fail("test database must be empty")
            await conn.run_sync(account.RightsSet.__table__.create)
            await conn.run_sync(account.Account.__table__.create)
            await conn.run_sync(account.Session.__table__.create)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        now = datetime.datetime.now()
        async with self.sessions.begin() as session:
            session.add(account.RightsSet(name="default", default_marker="default",
                                          permissions="game:create=0"))
            session.add(account.Account(id=1, username="test", registration_date=now))
            session.add(
                account.Session(
                    owner_id=1,
                    access_token=account.hash_session_token("old-access"),
                    refresh_token=account.hash_session_token("old-refresh"),
                    end_date_access=now - datetime.timedelta(minutes=1),
                    end_date_refresh=now + datetime.timedelta(days=1),
                )
            )

    async def asyncTearDown(self):
        async with self.engine.begin() as conn:
            await conn.run_sync(account.Session.__table__.drop)
            await conn.run_sync(account.Account.__table__.drop)
            await conn.run_sync(account.RightsSet.__table__.drop)
        await self.engine.dispose()

    async def test_refresh_works_when_browser_dropped_access_cookie(self):
        response = Response()
        with patch.object(account, "AsyncSessionLocal", self.sessions):
            await api_session.refresh_session(
                response, request(b"refreshToken=old-refresh")
            )
        self.assertIn("accessToken=", response.headers.getlist("set-cookie")[0])
        async with self.sessions() as session:
            row = (await session.execute(select(account.Session))).scalar_one()
        self.assertNotEqual(row.refresh_token, "old-refresh")

    async def test_access_token_authenticates_without_refresh_cookie(self):
        async with self.sessions.begin() as session:
            await session.execute(update(account.Session).values(end_date_access=datetime.datetime.now() + datetime.timedelta(minutes=1)))
        incoming = request(b"accessToken=old-access")
        with (
            patch.object(account, "AsyncSessionLocal", self.sessions),
            patch.object(account, "should_touch_session", return_value=False),
            patch.object(api_callback.tools, "check_token", unittest.mock.AsyncMock(return_value=True)),
        ):
            state = await account.check_access(incoming)
            context = await api_callback.callback_context(incoming, payload=None, access_token="old-access", authorization="Bearer test")
        self.assertTrue(state and state.authenticated)
        self.assertTrue(context.authenticated)

    async def test_expired_or_revoked_refresh_is_rejected(self):
        for values in (
            {
                "end_date_refresh": datetime.datetime.now()
                - datetime.timedelta(seconds=1)
            },
            {
                "end_date_refresh": datetime.datetime.now()
                + datetime.timedelta(days=1),
                "broken": "logout",
            },
        ):
            async with self.sessions.begin() as session:
                await session.execute(update(account.Session).values(**values))
            with patch.object(account, "AsyncSessionLocal", self.sessions):
                with self.assertRaises(standarts.UnauthorizedError):
                    await api_session.refresh_session(
                        Response(), request(b"refreshToken=old-refresh")
                    )

    async def test_ambiguous_refresh_token_is_rejected(self):
        now = datetime.datetime.now()
        async with self.sessions.begin() as session:
            session.add(
                account.Session(
                    owner_id=1,
                    access_token=account.hash_session_token("other-access"),
                    refresh_token=account.hash_session_token("old-refresh"),
                    end_date_access=now,
                    end_date_refresh=now + datetime.timedelta(days=1),
                )
            )
        with patch.object(account, "AsyncSessionLocal", self.sessions):
            with self.assertRaises(standarts.UnauthorizedError):
                await api_session.refresh_session(
                    Response(), request(b"refreshToken=old-refresh")
                )

    async def test_refresh_cannot_finish_after_token_expires_while_waiting(self):
        before = datetime.datetime.now()
        async with self.sessions.begin() as session:
            await session.execute(
                update(account.Session).values(
                    end_date_refresh=before + datetime.timedelta(seconds=40)
                )
            )
        moments = iter([before, before + datetime.timedelta(seconds=50)])

        class Clock:
            @staticmethod
            def now():
                return next(moments)

        with (
            patch.object(account, "AsyncSessionLocal", self.sessions),
            patch.object(api_session, "datetime", SimpleNamespace(datetime=Clock)),
        ):
            with self.assertRaises(standarts.UnauthorizedError):
                await api_session.refresh_session(
                    Response(), request(b"refreshToken=old-refresh")
                )
        async with self.sessions() as session:
            row = (await session.execute(select(account.Session))).scalar_one()
            self.assertEqual(
                row.refresh_token, account.hash_session_token("old-refresh")
            )

    async def test_refresh_lookup_index_can_be_added_to_existing_table(self):
        async with self.engine.begin() as conn:
            await conn.execute(
                text("ALTER TABLE sessions DROP INDEX ix_sessions_refresh_broken")
            )
        self.assertEqual(await check_and_install(self.engine, apply=False), 0)
        self.assertEqual(await check_and_install(self.engine, apply=True), 0)
        self.assertEqual(await check_and_install(self.engine, apply=True), 0)

    async def test_parallel_startups_retire_old_tokens_without_revoking_new_sessions(
        self,
    ):
        now = datetime.datetime.now()
        async with self.sessions.begin() as session:
            session.add_all(
                [
                    account.Session(
                        owner_id=1,
                        access_token="legacy-active",
                        refresh_token="legacy-refresh",
                        end_date_refresh=now,
                    ),
                    account.Session(
                        owner_id=1,
                        access_token="legacy-closed",
                        refresh_token="legacy-closed-refresh",
                        broken="logout",
                        end_date_refresh=now,
                    ),
                ]
            )

        async def startup():
            async with self.engine.begin() as connection:
                await account.retire_legacy_session_tokens(connection)

        await asyncio.wait_for(asyncio.gather(startup(), startup()), 5)
        async with self.sessions() as session:
            rows = (
                (
                    await session.execute(
                        select(account.Session).order_by(account.Session.id)
                    )
                )
                .scalars()
                .all()
            )
        self.assertEqual(
            (rows[0].broken, rows[0].access_token, rows[0].refresh_token),
            (
                None,
                account.hash_session_token("old-access"),
                account.hash_session_token("old-refresh"),
            ),
        )
        self.assertEqual(
            (rows[1].broken, rows[1].access_token, rows[1].refresh_token),
            ("newformat", None, None),
        )
        self.assertEqual(
            (rows[2].broken, rows[2].access_token, rows[2].refresh_token),
            ("logout", None, None),
        )

    async def test_parallel_refreshes_cannot_both_succeed_with_different_tokens(self):
        first_read, second_read, release = (
            asyncio.Event(),
            asyncio.Event(),
            asyncio.Event(),
        )
        calls = 0
        sessions = self.sessions

        class GateSession:
            def __init__(self):
                self.inner = sessions()

            async def __aenter__(self):
                await self.inner.__aenter__()
                return self

            async def __aexit__(self, *args):
                return await self.inner.__aexit__(*args)

            def __getattr__(self, name):
                return getattr(self.inner, name)

            async def execute(self, statement, *args, **kwargs):
                nonlocal calls
                is_session_read = "FROM sessions" in str(statement) and str(
                    statement
                ).lstrip().startswith("SELECT")
                if is_session_read:
                    calls += 1
                    number = calls
                result = await self.inner.execute(statement, *args, **kwargs)
                if is_session_read and number == 1:
                    first_read.set()
                    await asyncio.wait_for(release.wait(), 5)
                elif is_session_read and number == 2:
                    second_read.set()
                return result

        cookie = b"accessToken=old-access; refreshToken=old-refresh"
        with patch.object(account, "AsyncSessionLocal", GateSession):
            first = asyncio.create_task(
                api_session.refresh_session(Response(), request(cookie))
            )
            await asyncio.wait_for(first_read.wait(), 5)
            second = asyncio.create_task(
                api_session.refresh_session(Response(), request(cookie))
            )
            try:
                await asyncio.wait_for(second_read.wait(), 0.5)
            except TimeoutError:
                pass
            finally:
                release.set()
            results = await asyncio.wait_for(
                asyncio.gather(first, second, return_exceptions=True), 10
            )
        success = [item for item in results if not isinstance(item, Exception)]
        self.assertEqual(len(success), 1, results)
        self.assertEqual(
            sum(isinstance(item, standarts.UnauthorizedError) for item in results),
            1,
            results,
        )
