"""Compare optimized catalog search with its original query on local MySQL."""

import os
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import inspect, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from open_workshop_manager import standarts
from open_workshop_manager.mods import api_mod
from open_workshop_manager.sql_logic import sql_catalog as catalog

MYSQL_URL = os.environ.get("OW_MOD_SEARCH_TEST_MYSQL_URL")


@unittest.skipUnless(MYSQL_URL, "requires an isolated local MySQL database")
class ModNameSearchMySQLTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        url = make_url(MYSQL_URL)
        if (url.drivername != "mysql+aiomysql" or url.host not in {"localhost", "127.0.0.1"}
                or url.database != "ow_test_modsearch_api"):
            self.fail("test requires the local isolated ow_test_modsearch_api database")
        self.engine = create_async_engine(url)
        self.tables = [
            catalog.Game.__table__, catalog.Mod.__table__,
            catalog.ModVersion.__table__, catalog.ModBuild.__table__, catalog.search_builds,
        ]
        async with self.engine.begin() as conn:
            if await conn.run_sync(lambda sync: inspect(sync).get_table_names()):
                self.fail("MySQL test database must be empty")
            await conn.run_sync(lambda sync: catalog.Base.metadata.create_all(sync, tables=self.tables))
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.sessions.begin() as session:
            session.add(catalog.Game(id=1, name="Game", type="game", mods_count=0,
                                     mods_downloads=0, source="local"))
            session.add(catalog.Game(id=2, name="Other game", type="game", mods_count=0,
                                     mods_downloads=0, source="local"))
            await session.flush()
            names = ["Mod Alpha", "another mod", "Мод", "mod_foo", "mod%bar", "Café", "nothing"]
            for index, name in enumerate(names, 1):
                session.add(catalog.Mod(id=index, name=name, short_description=f"description {index}",
                                        rating=0, condition=0, public=0, source="local",
                                        downloads=index // 2, game=1 if index <= 4 else 2,
                                        adult=index % 2 == 0))

    async def asyncTearDown(self):
        async with self.engine.begin() as conn:
            await conn.run_sync(lambda sync: catalog.Base.metadata.drop_all(sync, tables=self.tables))
        await self.engine.dispose()

    async def test_search_matches_original_query(self):
        app = FastAPI()
        standarts.install_exception_handlers(app)
        app.include_router(api_mod.router)
        with (
            patch.object(catalog, "AsyncSessionLocal", self.sessions),
            patch.object(api_mod, "_load_mod_vote_counts", AsyncMock(return_value={})),
        ):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://local.test") as client:
                for name in (None, "mod", "мод", "cafe", "%", "_", "missing"):
                    for sort in ("downloads", "-downloads"):
                        for adult in (-1, 0, 1):
                            for page in (0, 1, 5):
                                for game_id in (None, 1):
                                    with self.subTest(name=name, sort=sort, adult=adult, page=page, game_id=game_id):
                                        filters = [catalog.Mod.condition == 0, catalog.Mod.public == 0]
                                        if name is not None:
                                            filters.append(catalog.Mod.name.ilike(f"%{name}%"))
                                        if game_id is not None:
                                            filters.append(catalog.Mod.game == game_id)
                                        if adult != -1:
                                            filters.append(catalog.Mod.adult == bool(adult))
                                        ordering = ((catalog.Mod.downloads.desc(), catalog.Mod.id.desc())
                                                    if sort.startswith("-")
                                                    else (catalog.Mod.downloads.asc(), catalog.Mod.id.asc()))
                                        async with self.sessions() as session:
                                            expected = (await session.execute(
                                                select(catalog.Mod).where(*filters).order_by(*ordering)
                                            )).scalars().all()
                                            expected_ids = [row.id for row in expected]
                                        params = {"adult": adult, "sort": sort, "page": page,
                                                  "page_size": 2, "include": "short_description"}
                                        if name is not None:
                                            params["name"] = name
                                        if game_id is not None:
                                            params["game_id"] = game_id
                                        response = await client.get("/mods", params=params)
                                        self.assertEqual(response.status_code, 200, response.text)
                                        body = response.json()
                                        self.assertEqual(body["pagination"]["total"], len(expected_ids))
                                        items = body["items"]
                                        self.assertEqual([item["id"] for item in items], expected_ids[page * 2:page * 2 + 2])
                                        self.assertTrue(all(item["short_description"] == f"description {item['id']}" for item in items))
