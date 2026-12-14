"""Game ownership and Access context against an isolated database."""

import datetime
import pathlib
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from open_workshop_manager.access import api_callback
from open_workshop_manager.association import api_association_control as associations
from open_workshop_manager.games import api_game
from open_workshop_manager.sql_logic import sql_account as account, sql_catalog as catalog


class GameAuthorshipTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as conn:
            await conn.run_sync(lambda c: account.Base.metadata.create_all(c, tables=[account.Account.__table__, account.game_and_author]))
            await conn.run_sync(lambda c: catalog.Base.metadata.create_all(c, tables=[catalog.Game.__table__]))
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.sessions.begin() as session:
            session.add_all([
                account.Account(id=1, username="owner", registration_date=datetime.datetime.now()),
                account.Account(id=2, username="author", registration_date=datetime.datetime.now()),
            ])
        self.request = SimpleNamespace(url="http://local.test/games/1")
        self.access = SimpleNamespace(authenticated=True, owner_id=1,
                                      edit=SimpleNamespace(authors=SimpleNamespace(value=True)))

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def test_creation_transfer_and_context(self):
        from fastapi import Response
        access = SimpleNamespace(authenticated=True, owner_id=1, add=SimpleNamespace(value=True))
        with patch.object(catalog, "AsyncSessionLocal", self.sessions), patch.object(api_game.tools, "access_game_add", AsyncMock(return_value=access)):
            game = await api_game.create_game(Response(), self.request, api_game.GameCreate(name="Game"))
        async with self.sessions() as session:
            owner = await api_callback._load_games(session, 1, [game.id])
            self.assertTrue(owner[0].owner)

        with patch.object(catalog, "AsyncSessionLocal", self.sessions), patch.object(associations.tools, "access_game_action", AsyncMock(return_value=self.access)):
            await associations.put_game_author(self.request, game.id, 2, associations.ModAuthorUpsert(owner=False))
            with self.assertRaises(associations.standarts.ConflictError):
                await associations.delete_game_author(self.request, game.id, 1)
            with self.assertRaises(associations.standarts.ConflictError):
                await associations.put_game_author(self.request, game.id, 1, associations.ModAuthorUpsert(owner=False))
            await associations.put_game_author(self.request, game.id, 2, associations.ModAuthorUpsert(owner=True))
            await associations.delete_game_author(self.request, game.id, 1)

        async with self.sessions() as session:
            rows = (await session.execute(select(account.game_and_author))).all()
            self.assertEqual([(r.user_id, r.owner) for r in rows], [(2, True)])
            self.assertTrue((await api_callback._load_games(session, 2, [game.id]))[0].owner)
            self.assertFalse((await api_callback._load_games(session, 1, [game.id]))[0].member)

    async def test_forbidden_author_change(self):
        self.access.edit.authors.value = False
        with patch.object(catalog, "AsyncSessionLocal", self.sessions), patch.object(associations.tools, "access_game_action", AsyncMock(return_value=self.access)):
            with self.assertRaises(associations.standarts.ForbiddenError):
                await associations.put_game_author(self.request, 1, 2, associations.ModAuthorUpsert(owner=True))
