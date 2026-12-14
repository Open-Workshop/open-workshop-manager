from __future__ import annotations

import datetime
import unittest
from http.cookies import SimpleCookie
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session as SyncSession
from starlette.requests import Request
from starlette.responses import Response

from open_workshop_manager import standarts
from open_workshop_manager.access import api_callback
from open_workshop_manager.social import api_session
from open_workshop_manager.sql_logic import sql_account as account


class SessionTokensStorageTests(unittest.IsolatedAsyncioTestCase):
    async def test_old_sessions_are_retired_without_touching_new_or_prior_reasons(self):
        engine = create_engine("sqlite:///:memory:")
        account.Session.__table__.create(engine)
        now = datetime.datetime.now()
        with SyncSession(engine, expire_on_commit=False) as db:
            db.add_all(
                [
                    account.Session(
                        id=1,
                        owner_id=1,
                        access_token="old-access",
                        refresh_token="old-refresh",
                        end_date_refresh=now,
                    ),
                    account.Session(
                        id=2,
                        owner_id=1,
                        access_token="old-access-2",
                        refresh_token="old-refresh-2",
                        broken="logout",
                        end_date_refresh=now,
                    ),
                    account.Session(
                        id=3,
                        owner_id=1,
                        access_token=account.hash_session_token("new-access"),
                        refresh_token=account.hash_session_token("new-refresh"),
                        end_date_refresh=now,
                    ),
                    account.Session(
                        id=4,
                        owner_id=1,
                        access_token=account.hash_session_token("mixed-access"),
                        refresh_token="old-refresh-4",
                        end_date_refresh=now,
                    ),
                ]
            )
            db.commit()

            class Connection:
                async def execute(self, statement):
                    return db.execute(statement)

            await account.retire_legacy_session_tokens(Connection())
            await account.retire_legacy_session_tokens(Connection())
            db.commit()
            first, closed, current, mixed = (
                db.execute(select(account.Session).order_by(account.Session.id))
                .scalars()
                .all()
            )
            self.assertEqual(
                (first.broken, first.access_token, first.refresh_token),
                ("newformat", None, None),
            )
            self.assertEqual(
                (closed.broken, closed.access_token, closed.refresh_token),
                ("logout", None, None),
            )
            self.assertEqual(
                (current.broken, current.access_token, current.refresh_token),
                (
                    None,
                    account.hash_session_token("new-access"),
                    account.hash_session_token("new-refresh"),
                ),
            )
            self.assertEqual(
                (mixed.broken, mixed.access_token, mixed.refresh_token),
                ("newformat", None, None),
            )
        engine.dispose()


class CookieScopeTests(unittest.IsolatedAsyncioTestCase):
    def test_refresh_cookie_is_sent_only_to_refresh_endpoint(self):
        app = FastAPI()

        @app.get("/login")
        def login(response: Response):
            now = datetime.datetime.now()
            api_session._set_session_cookies(response, "access", "refresh", now + datetime.timedelta(minutes=40), now + datetime.timedelta(days=60), 1)
            return {"ok": True}

        @app.get("/mods")
        def ordinary(request: Request):
            return dict(request.cookies)

        @app.post("/sessions/current/refresh")
        def refresh(request: Request):
            return dict(request.cookies)

        with patch.object(api_session.config, "COOKIE_SECURE", False):
            with TestClient(app, base_url="http://testserver") as client:
                client.cookies.set("refreshToken", "old-root", domain="testserver.local", path="/")
                client.get("/login")
                ordinary = client.get("/mods").json()
                refreshed = client.post("/sessions/current/refresh").json()
        self.assertEqual(ordinary["accessToken"], "access")
        self.assertNotIn("refreshToken", ordinary)
        self.assertEqual(refreshed["refreshToken"], "refresh")

    async def test_database_values_cannot_be_replayed_as_session_tokens(self):
        engine = create_engine("sqlite:///:memory:")
        account.RightsSet.__table__.create(engine)
        account.Account.__table__.create(engine)
        account.Session.__table__.create(engine)
        with SyncSession(engine, expire_on_commit=False) as db:
            db.add(account.RightsSet(name="standard", default_marker="default", permissions=""))
            db.add(
                account.Account(
                    id=1, username="test", registration_date=datetime.datetime.now()
                )
            )
            db.commit()

            class Adapter:
                async def __aenter__(self):
                    return self

                async def __aexit__(self, *_args):
                    pass

                async def execute(self, statement):
                    return db.execute(statement)

                async def get(self, model, key, **_kwargs):
                    return db.get(model, key)

                async def commit(self):
                    db.commit()

            tokens = await account.gen_session(user_id=1, session=Adapter())
            db.commit()
            stored = db.execute(select(account.Session)).scalar_one()
            request = Request(
                {
                    "type": "http",
                    "method": "POST",
                    "path": "/sessions/current/refresh",
                    "headers": [
                        (b"cookie", f"refreshToken={stored.refresh_token}".encode())
                    ],
                }
            )
            with patch.object(account, "AsyncSessionLocal", Adapter):
                with self.assertRaises(standarts.UnauthorizedError):
                    await api_session.refresh_session(Response(), request)
            self.assertNotEqual(stored.access_token, tokens["access"]["token"])
            self.assertNotEqual(stored.refresh_token, tokens["refresh"]["token"])
            self.assertEqual(
                stored.access_token,
                account.hash_session_token(tokens["access"]["token"]),
            )
            self.assertEqual(
                stored.refresh_token,
                account.hash_session_token(tokens["refresh"]["token"]),
            )
            real_cookie = f'accessToken={tokens["access"]["token"]}; refreshToken={tokens["refresh"]["token"]}'.encode()
            request = Request(
                {
                    "type": "http",
                    "method": "POST",
                    "path": "/",
                    "headers": [(b"cookie", real_cookie)],
                }
            )
            with (
                patch.object(account, "AsyncSessionLocal", Adapter),
                patch.object(account, "should_touch_session", return_value=False),
            ):
                self.assertTrue((await account.check_access(request)).authenticated)
                response = Response()
                await api_session.refresh_session(response, request)
            self.assertNotEqual(
                stored.refresh_token,
                account.hash_session_token(tokens["refresh"]["token"]),
            )
            cookies = SimpleCookie()
            for value in response.headers.getlist("set-cookie"):
                cookies.load(value)
            new_access, new_refresh = (
                cookies["accessToken"].value,
                cookies["refreshToken"].value,
            )
            self.assertEqual(
                stored.access_token, account.hash_session_token(new_access)
            )
            self.assertEqual(
                stored.refresh_token, account.hash_session_token(new_refresh)
            )
            new_request = Request(
                {
                    "type": "http",
                    "method": "POST",
                    "path": "/",
                    "headers": [
                        (
                            b"cookie",
                            f"accessToken={new_access}; refreshToken={new_refresh}".encode(),
                        )
                    ],
                }
            )
            with (
                patch.object(account, "AsyncSessionLocal", Adapter),
                patch.object(account, "should_touch_session", return_value=False),
                patch.object(
                    api_callback.tools, "check_token", AsyncMock(return_value=True)
                ),
            ):
                context = await api_callback.callback_context(
                    new_request,
                    payload=None,
                    access_token=new_access,
                    authorization="Bearer test",
                )
                self.assertTrue(context.authenticated)
                await api_session.logout(Response(), new_request)
                self.assertFalse(await account.check_access(new_request))
        engine.dispose()
