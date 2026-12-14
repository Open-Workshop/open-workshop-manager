"""Game ownership and schema migration against a disposable local MySQL."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy import insert, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from open_workshop_manager.association import api_association_control as associations
from open_workshop_manager.sql_logic import sql_account as account, sql_catalog as catalog
from tests.integration.test_reputation_mysql import ConcurrentVoteMySQLTests


class GameAuthorshipMySQLTests(ConcurrentVoteMySQLTests):
    async def test_parallel_transfers_leave_exactly_one_owner(self):
        async with self.sessions.begin() as session:
            session.add(catalog.Game(id=21, name="Game", type="game", mods_count=0, mods_downloads=0, source="local"))
            await session.execute(insert(account.game_and_author).values(game_id=21, user_id=1, owner=True))

        waiting = 0
        both_started = asyncio.Event()

        class BarrierSession(AsyncSession):
            async def get(self, entity, ident, **kwargs):
                nonlocal waiting
                if entity is catalog.Game and kwargs.get("with_for_update"):
                    waiting += 1
                    if waiting == 2:
                        both_started.set()
                    await asyncio.wait_for(both_started.wait(), 5)
                return await super().get(entity, ident, **kwargs)

        sessions = async_sessionmaker(self.engine, class_=BarrierSession, expire_on_commit=False)
        access = SimpleNamespace(authenticated=True, owner_id=1, edit=SimpleNamespace(authors=SimpleNamespace(value=True)))
        request = SimpleNamespace(url="http://local.test/games/21")
        with patch.object(catalog, "AsyncSessionLocal", sessions), patch.object(associations.tools, "access_game_action", AsyncMock(return_value=access)):
            await asyncio.wait_for(asyncio.gather(*(
                associations.put_game_author(request, 21, user_id, associations.ModAuthorUpsert(owner=True))
                for user_id in (2, 3)
            )), 10)

        async with self.sessions() as session:
            rows = (await session.execute(select(account.game_and_author.c.user_id, account.game_and_author.c.owner).where(account.game_and_author.c.game_id == 21))).all()
        self.assertEqual(len([row for row in rows if row.owner]), 1)
        self.assertEqual({row.user_id for row in rows}, {1, 2, 3})

    async def test_migration_adds_game_rights_without_assigning_existing_games(self):
        async with self.engine.begin() as conn:
            await conn.execute(text("DROP TABLE games_and_authors"))
            await conn.execute(text("ALTER TABLE accounts DROP COLUMN publish_games, DROP COLUMN change_self_games, DROP COLUMN change_games, DROP COLUMN change_authorship_games, DROP COLUMN delete_games"))
            await conn.execute(text("INSERT INTO games (id, name, type, mods_downloads, mods_count, source, `condition`) VALUES (21, 'Existing', 'game', 0, 0, 'local', 0)"))
            migration = (Path(__file__).resolve().parents[2] / "db/migrations/20261214_game_authorship.sql").read_text(encoding="utf-8")
            for statement in migration.split(";"):
                if statement.strip():
                    await conn.execute(text(statement))
            rights = (await conn.execute(text("SELECT publish_games, change_self_games, change_games, change_authorship_games, delete_games FROM accounts WHERE id=1"))).one()
            self.assertEqual(tuple(rights), (0, 1, 0, 0, 0))
            self.assertEqual(await conn.scalar(text("SELECT COUNT(*) FROM games_and_authors")), 0)
