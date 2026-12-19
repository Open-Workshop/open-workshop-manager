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
            await conn.run_sync(lambda c: account.Base.metadata.create_all(c, tables=[account.RightsSet.__table__, account.Account.__table__, account.game_and_author, account.game_mod_moderators, account.mod_and_author]))
            await conn.run_sync(lambda c: catalog.Base.metadata.create_all(c, tables=[catalog.Game.__table__, catalog.Mod.__table__]))
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.sessions.begin() as session:
            session.add_all([
                account.RightsSet(id=10, name="game_moderator", default_marker="game_moderator", permissions="mod:admin:game=1"),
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
            moderator = (await session.execute(select(account.game_mod_moderators).where(
                account.game_mod_moderators.c.game_id == game.id, account.game_mod_moderators.c.user_id == 1
            ))).one()
            self.assertEqual(moderator.rights_set_id, 10)

        # Revoking moderation does not revoke ownership and does not recreate
        # the moderation assignment merely because the account is the owner.
        with patch.object(catalog, "AsyncSessionLocal", self.sessions), patch.object(associations.tools, "access_admin", AsyncMock()):
            await associations.delete_game_mod_moderator(self.request, game.id, 1)
        async with self.sessions() as session:
            self.assertIsNone((await session.execute(select(account.game_mod_moderators))).first())
            self.assertTrue((await api_callback._load_games(session, 1, [game.id]))[0].owner)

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

    async def test_game_moderation_is_limited_to_assigned_game(self):
        async with self.sessions.begin() as session:
            session.add_all([
                catalog.Game(id=1, name="One", type="game", mods_count=0, mods_downloads=0, source="local"),
                catalog.Game(id=2, name="Two", type="game", mods_count=0, mods_downloads=0, source="local"),
                catalog.Mod(id=11, name="Mod one", game=1, size_direct=1, size_torrent=1, condition=0, public=2, source="local", downloads=0, adult=False),
                catalog.Mod(id=12, name="Mod two", game=2, size_direct=1, size_torrent=1, condition=0, public=2, source="local", downloads=0, adult=False),
            ])
            await session.execute(account.game_mod_moderators.insert().values(game_id=1, user_id=1, rights_set_id=10))
        async with self.sessions() as session:
            rows = {row.mod_id: row for row in await api_callback._load_mods(session, 1, [11, 12])}
            self.assertEqual(rows[11].game_permissions, "mod:admin:game=1")
            self.assertEqual(rows[12].game_permissions, "")
        with patch.object(catalog, "AsyncSessionLocal", self.sessions), patch.object(associations.tools, "access_admin", AsyncMock()):
            await associations.delete_game_mod_moderator(self.request, 1, 1)
        async with self.sessions() as session:
            self.assertEqual((await api_callback._load_mods(session, 1, [11]))[0].game_permissions, "")
