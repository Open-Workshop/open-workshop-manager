from __future__ import annotations

import datetime
import unittest
from unittest.mock import AsyncMock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import Session as SyncSession
from starlette.requests import Request
from starlette.responses import Response

from open_workshop_manager.access import api_callback
from open_workshop_manager.social import api_session
from open_workshop_manager.sql_logic import sql_account as account


class SessionExpirationTests(unittest.IsolatedAsyncioTestCase):
    async def test_expired_tokens_are_not_accepted_by_manager_and_callback(self):
        now = datetime.datetime.now()
        engine = create_engine("sqlite:///:memory:")
        account.RightsSet.__table__.create(engine)
        account.Account.__table__.create(engine)
        account.Session.__table__.create(engine)
        with SyncSession(engine, expire_on_commit=False) as db:
            db.add(account.RightsSet(name="standard", default_marker="default", permissions=""))
            db.add(account.Account(id=1, username="test", registration_date=now))
            db.add(
                account.Session(
                    owner_id=1,
                    access_token=account.hash_session_token("access"),
                    refresh_token=account.hash_session_token("refresh"),
                    end_date_access=now - datetime.timedelta(seconds=1),
                    end_date_refresh=now + datetime.timedelta(days=1),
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

            request = Request(
                {
                    "type": "http",
                    "method": "POST",
                    "path": "/",
                    "headers": [
                        (b"cookie", b"accessToken=access; refreshToken=refresh")
                    ],
                }
            )
            row = db.query(account.Session).one()
            cases = [
                (
                    now - datetime.timedelta(seconds=1),
                    now + datetime.timedelta(days=1),
                    False,
                ),
                (
                    now + datetime.timedelta(days=1),
                    now - datetime.timedelta(seconds=1),
                    False,
                ),
                (None, now + datetime.timedelta(days=1), False),
                (now + datetime.timedelta(days=1), None, False),
                (
                    now + datetime.timedelta(minutes=1),
                    now + datetime.timedelta(days=1),
                    True,
                ),
            ]
            for access_end, refresh_end, expected in cases:
                with self.subTest(access_end=access_end, refresh_end=refresh_end):
                    row.end_date_access, row.end_date_refresh = access_end, refresh_end
                    db.commit()
                    with (
                        patch.object(account, "AsyncSessionLocal", Adapter),
                        patch.object(
                            account, "should_touch_session", return_value=False
                        ),
                        patch.object(
                            api_callback.tools,
                            "check_token",
                            AsyncMock(return_value=True),
                        ),
                    ):
                        result = await account.check_access(request)
                        context = await api_callback.callback_context(
                            request,
                            payload=None,
                            access_token="access",
                            authorization="Bearer test",
                        )
                    self.assertEqual(context.authenticated, expected)
                    self.assertEqual(bool(result), expected)
            row.end_date_access = now - datetime.timedelta(seconds=1)
            row.end_date_refresh = now + datetime.timedelta(days=1)
            db.commit()
            with patch.object(account, "AsyncSessionLocal", Adapter):
                response = Response()
                refreshed = await api_session.refresh_session(response, request)
            self.assertGreater(refreshed.access_expires_at, now)
            self.assertNotEqual(row.access_token, "access")
            self.assertNotEqual(row.refresh_token, "refresh")
        engine.dispose()
