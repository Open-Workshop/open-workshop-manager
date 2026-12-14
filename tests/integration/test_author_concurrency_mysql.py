"""Exercise simultaneous author assignments against disposable MySQL."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy import func, insert, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from open_workshop_manager.access import api_callback
from open_workshop_manager.association import api_association_control
from open_workshop_manager.modpacks import api_modpack
from open_workshop_manager.sql_logic import sql_account as account, sql_catalog as catalog
from tests.integration.test_reputation_mysql import ConcurrentVoteMySQLTests


class AuthorConcurrencyMySQLTests(ConcurrentVoteMySQLTests):
    async def test_parallel_mod_author_assignment(self):
        await self._exercise_assignment(modpack=False)

    async def test_parallel_modpack_author_assignment(self):
        await self._exercise_assignment(modpack=True)

    async def test_parallel_mod_ownership_transfers(self):
        await self._exercise_assignment(modpack=False, transfer=True)

    async def test_parallel_modpack_ownership_transfers(self):
        await self._exercise_assignment(modpack=True, transfer=True)

    async def test_migration_refuses_duplicates_without_removing_rows(self):
        async with self.engine.begin() as conn:
            await conn.execute(text("ALTER TABLE mods_and_authors DROP INDEX ix_mods_and_authors_mod_user, "
                                    "ADD INDEX ix_mods_and_authors_mod_user (mod_id, user_id)"))
            await conn.execute(insert(account.mod_and_author), [
                {"mod_id": 7, "user_id": 1, "owner": True},
                {"mod_id": 7, "user_id": 1, "owner": False},
            ])

        migration = (Path(__file__).resolve().parents[2] / "db/migrations/20261212_unique_mod_authors.sql").read_text()
        first_alter = migration.split(";")[0]
        with self.assertRaises(IntegrityError):
            async with self.engine.begin() as conn:
                await conn.execute(text(first_alter))
        async with self.engine.connect() as conn:
            count = await conn.scalar(select(func.count()).select_from(account.mod_and_author))
            index = (await conn.execute(text("SHOW INDEX FROM mods_and_authors WHERE Key_name = "
                                             "'ix_mods_and_authors_mod_user'"))).mappings().first()
        self.assertEqual(count, 2)
        self.assertEqual(index["Non_unique"], 1)

    async def test_migration_adds_unique_indexes(self):
        async with self.engine.begin() as conn:
            for table, index, columns in (
                ("mods_and_authors", "ix_mods_and_authors_mod_user", "mod_id, user_id"),
                ("modpacks_and_authors", "ix_modpacks_and_authors_modpack_user", "modpack_id, user_id"),
            ):
                await conn.execute(text(f"ALTER TABLE {table} DROP INDEX {index}, ADD INDEX {index} ({columns})"))
        migration = (Path(__file__).resolve().parents[2] / "db/migrations/20261212_unique_mod_authors.sql").read_text()
        async with self.engine.begin() as conn:
            for statement in migration.split(";"):
                if statement.strip():
                    await conn.execute(text(statement))
            for table, index in (("mods_and_authors", "ix_mods_and_authors_mod_user"),
                                 ("modpacks_and_authors", "ix_modpacks_and_authors_modpack_user")):
                row = (await conn.execute(text(f"SHOW INDEX FROM {table} WHERE Key_name = '{index}'"))).mappings().first()
                self.assertEqual(row["Non_unique"], 0)

    async def _exercise_assignment(self, *, modpack, transfer=False):
        waiting = 0
        both_started = asyncio.Event()
        relation = account.modpack_and_author if modpack else account.mod_and_author
        parent_model = catalog.Modpack if modpack else catalog.Mod

        class BarrierSession(AsyncSession):
            async def get(self, entity, ident, **kwargs):
                nonlocal waiting
                if entity is parent_model and kwargs.get("with_for_update"):
                    waiting += 1
                    if waiting == 2:
                        both_started.set()
                    await asyncio.wait_for(both_started.wait(), 3)
                return await super().get(entity, ident, **kwargs)

        sessions = async_sessionmaker(self.engine, class_=BarrierSession, expire_on_commit=False)
        access = SimpleNamespace(authenticated=True, owner_id=1, edit=SimpleNamespace(authors=SimpleNamespace(value=True)))
        request = SimpleNamespace(url="http://local.test/")
        payload = api_association_control.ModAuthorUpsert(owner=transfer)

        async def assign(author_id):
            if modpack:
                return await api_modpack.put_modpack_author(request, 17, author_id, payload)
            return await api_association_control.put_mod_author(request, 7, author_id, payload)

        with (
            patch.object(account, "AsyncSessionLocal", sessions),
            patch.object(catalog, "AsyncSessionLocal", sessions),
            patch.object(api_association_control.tools, "access_mod_action", AsyncMock(return_value=access)),
            patch.object(api_association_control, "_ensure_mod_exists", AsyncMock()),
            patch.object(api_modpack.tools, "access_modpack_action", AsyncMock(return_value=access)),
        ):
            await asyncio.wait_for(asyncio.gather(assign(1), assign(2 if transfer else 1)), 8)

        async with self.sessions() as session:
            count = await session.scalar(select(func.count()).select_from(relation))
            owners = await session.scalar(select(func.count()).select_from(relation).where(relation.c.owner.is_(True)))
            account1 = await session.get(account.Account, 1)
            load = api_callback._load_modpacks if modpack else api_callback._load_mods
            context1 = (await load(session, 1, [17 if modpack else 7]))[0]
            context2 = (await load(session, 2, [17 if modpack else 7]))[0]
        self.assertEqual(count, 2 if transfer else 1)
        self.assertEqual(owners, 1 if transfer else 0)
        self.assertEqual(int(context1.owner) + int(context2.owner), 1 if transfer else 0)
        if not transfer:
            self.assertTrue(context1.member)
        if not modpack:
            self.assertEqual(account1.author_mods, 1)
