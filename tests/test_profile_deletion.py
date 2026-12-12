"""Durable profile deletion on an isolated database."""

import asyncio
import datetime
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy import create_engine, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from open_workshop_manager.social import api_profile, profile_deletion
from open_workshop_manager.sql_logic import sql_account as account
from open_workshop_manager.sql_logic import sql_catalog as catalog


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

    async def scalar(self, statement):
        return self.session.scalar(statement)

    def add(self, row):
        self.session.add(row)

    async def delete(self, row):
        self.session.delete(row)

    async def commit(self):
        self.session.commit()


class ProfileDeletionTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        account.Account.__table__.create(self.engine)
        account.Session.__table__.create(self.engine)
        account.ProfileDeletion.__table__.create(self.engine)
        account.blocked_account_creation.create(self.engine)
        catalog.UploadJob.__table__.create(self.engine)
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
                    avatar_url="local.png",
                    google_id="provider",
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

    def process(self):
        async def run():
            with (
                patch.object(
                    account,
                    "AsyncSessionLocal",
                    return_value=SessionAdapter(self.session),
                ),
                patch.object(
                    profile_deletion.settings,
                    "profile_deletion_retry_seconds",
                    return_value=5,
                ),
                patch.object(
                    profile_deletion.tools, "storage_file_delete", self.storage
                ),
            ):
                return await profile_deletion.process_one()

        return asyncio.run(run())

    def retry_now(self, user_id):
        self.session.get(account.ProfileDeletion, user_id).retry_at = None
        self.session.commit()

    def test_multiple_profiles_can_be_deleted_with_unique_usernames(self):
        self.assertEqual(self.delete(7).status_code, 202)
        self.assertEqual(self.delete(8).status_code, 202)
        self.session.expire_all()
        self.assertIsNone(self.session.get(account.Account, 7).username)
        self.assertIsNone(self.session.get(account.Account, 8).username)
        self.storage.assert_not_awaited()
        self.assertTrue(self.process())
        self.assertTrue(self.process())
        self.storage.assert_awaited_once_with(type="avatar", path="8.png")
        self.session.expire_all()
        self.assertIsNone(self.session.get(account.ProfileDeletion, 8))
        self.assertIsNone(self.session.get(account.Account, 8).google_id)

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
        self.assertIsNone(self.session.get(account.ProfileDeletion, 8))

    def test_storage_failure_leaves_profile_hidden_until_retry_succeeds(self):
        self.session.add(account.Session(id=1, owner_id=8, broken=None))
        self.session.commit()
        self.assertEqual(self.delete(8).status_code, 202)
        self.storage.return_value = False
        self.assertTrue(self.process())
        self.session.expire_all()
        user = self.session.get(account.Account, 8)
        self.assertIsNone(user.username)
        self.assertEqual(user.avatar_url, "")
        self.assertEqual(user.google_id, "provider")
        self.assertEqual(self.session.get(account.Session, 1).broken, "account deleted")
        self.assertIsNotNone(self.session.get(account.ProfileDeletion, 8))
        self.assertEqual(
            self.session.execute(select(account.blocked_account_creation)).all(), []
        )
        self.retry_now(8)
        self.storage.return_value = True
        self.assertTrue(self.process())
        self.session.expire_all()
        self.assertIsNone(self.session.get(account.ProfileDeletion, 8))
        self.assertIsNone(self.session.get(account.Account, 8).google_id)
        self.assertEqual(
            len(self.session.execute(select(account.blocked_account_creation)).all()), 1
        )

    def test_commit_failure_after_storage_keeps_hidden_profile_retryable(self):
        self.assertEqual(self.delete(8).status_code, 202)
        with patch.object(
            SessionAdapter,
            "commit",
            AsyncMock(side_effect=RuntimeError("commit failed")),
        ):
            with self.assertRaisesRegex(RuntimeError, "commit failed"):
                self.process()
        self.session.expire_all()
        self.assertIsNone(self.session.get(account.Account, 8).username)
        self.assertEqual(self.session.get(account.Account, 8).google_id, "provider")
        self.assertIsNotNone(self.session.get(account.ProfileDeletion, 8))
        self.assertTrue(self.process())
        self.assertEqual(self.storage.await_count, 2)
        self.session.expire_all()
        self.assertIsNone(self.session.get(account.ProfileDeletion, 8))

    def test_pending_avatar_upload_is_finished_before_cleanup(self):
        self.session.add(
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
        self.session.commit()
        self.assertEqual(self.delete(8).status_code, 202)
        self.assertTrue(self.process())
        self.storage.assert_not_awaited()
        self.session.get(catalog.UploadJob, "avatar").status = "failed"
        self.retry_now(8)
        self.assertTrue(self.process())
        self.assertEqual(
            {call.kwargs["path"] for call in self.storage.await_args_list},
            {"8.png", "8.webp"},
        )

    def test_hidden_account_cannot_start_a_new_session(self):
        self.assertEqual(self.delete(8).status_code, 202)

        async def create():
            return await account.gen_session(
                user_id=8, session=SessionAdapter(self.session)
            )

        with self.assertRaises(api_profile.standarts.UnauthorizedError):
            asyncio.run(create())
