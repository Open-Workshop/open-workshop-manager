"""Account deletion and username uniqueness on an isolated database."""

import asyncio
import datetime
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy import create_engine, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from open_workshop_manager.social import api_profile
from open_workshop_manager.sql_logic import sql_account as account


class SessionAdapter:
    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, *_args):
        if exc_type is not None:
            self.session.rollback()

    async def get(self, model, key, **kwargs):
        return self.session.get(model, key, **kwargs)

    async def execute(self, statement):
        return self.session.execute(statement)

    async def flush(self):
        self.session.flush()

    async def commit(self):
        self.session.commit()


class ProfileDeletionTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        account.Account.__table__.create(self.engine)
        account.Session.__table__.create(self.engine)
        account.blocked_account_creation.create(self.engine)
        self.session = Session(self.engine, expire_on_commit=False)
        self.session.add_all(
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
        self.session.commit()
        self.storage = AsyncMock(return_value=True)

    def tearDown(self):
        self.session.close()
        self.engine.dispose()

    def delete(self, user_id):
        request = SimpleNamespace(url="http://local.test/profiles")
        access = SimpleNamespace(authenticated=True, delete=SimpleNamespace(value=True))

        async def run():
            with (
                patch.object(
                    account,
                    "AsyncSessionLocal",
                    return_value=SessionAdapter(self.session),
                ),
                patch.object(
                    api_profile.tools, "access_profile", AsyncMock(return_value=access)
                ),
                patch.object(api_profile.tools, "storage_file_delete", self.storage),
            ):
                return await api_profile.delete_profile(request, user_id)

        return asyncio.run(run())

    def test_multiple_profiles_can_be_deleted_with_unique_usernames(self):
        self.assertEqual(self.delete(7).status_code, 204)
        self.assertEqual(self.delete(8).status_code, 204)
        self.session.expire_all()
        self.assertIsNone(self.session.get(account.Account, 7).username)
        self.assertIsNone(self.session.get(account.Account, 8).username)
        self.storage.assert_awaited_once_with(type="avatar", path="8.webp")

    def test_database_rejection_does_not_delete_avatar(self):
        with self.engine.begin() as conn:
            conn.exec_driver_sql(
                "CREATE TRIGGER refuse_delete BEFORE UPDATE ON accounts WHEN NEW.id=8 BEGIN SELECT RAISE(FAIL, 'refused'); END"
            )
        with self.assertRaises(IntegrityError):
            self.delete(8)
        self.storage.assert_not_awaited()
        self.session.expire_all()
        self.assertEqual(self.session.get(account.Account, 8).username, "Second")
        self.assertEqual(self.session.get(account.Account, 8).avatar_url, "local.webp")

    def test_storage_failure_leaves_account_and_sessions_intact(self):
        self.session.add(account.Session(id=1, owner_id=8, broken=None))
        self.session.commit()
        self.storage.return_value = False
        with self.assertRaises(api_profile.standarts.AvatarDeletionFailedError):
            self.delete(8)
        self.session.expire_all()
        self.assertEqual(self.session.get(account.Account, 8).username, "Second")
        self.assertEqual(self.session.get(account.Account, 8).avatar_url, "local.webp")
        self.assertIsNone(self.session.get(account.Session, 1).broken)
        self.assertEqual(
            self.session.execute(select(account.blocked_account_creation)).all(), []
        )
