"""Versions, pinned compositions and previous-schema migration on isolated MySQL."""

import asyncio
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI
from sqlalchemy import inspect, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from migration_scripts import mod_versions as migration
from open_workshop_manager import standarts, tools
from open_workshop_manager.modpacks import api_modpack
from open_workshop_manager.mods import api_mod, api_mod_build, versions
from open_workshop_manager.sql_logic import sql_catalog as db
from open_workshop_manager.uploads import api_uploads

URL = os.environ.get("OW_TRANSACTION_TEST_MYSQL_URL")


@unittest.skipUnless(URL, "requires empty local MySQL")
class VersionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        url = make_url(URL)
        if (
            url.drivername != "mysql+aiomysql"
            or url.host not in ("127.0.0.1", "localhost")
            or url.database not in ("ow_test_txn_atomicity", "ow_versions_test")
        ):
            self.fail("Use only a local isolated test database")
        self.engine = create_async_engine(url)
        self.addAsyncCleanup(self.engine.dispose)
        async with self.engine.begin() as conn:
            if await conn.run_sync(lambda c: inspect(c).get_table_names()):
                self.fail("test database must be empty")
            self.addAsyncCleanup(self.drop)
            tables = [
                t
                for t in db.Base.metadata.sorted_tables
                if t not in migration.TABLES and t is not db.modpacks_and_mods
            ]
            await conn.run_sync(lambda c: db.Base.metadata.create_all(c, tables=tables))
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.sessions.begin() as s:
            s.add(
                db.Game(
                    id=1,
                    name="Example",
                    type="game",
                    source="local",
                    mods_downloads=0,
                    mods_count=2,
                )
            )
            await s.flush()
            s.add(db.Modpack(id=1, game=1, name="Pack", source="local"))
            s.add(db.Tag(id=1, game_id=1, name="Fabric", language="all"))
            for mid in [1, 2, 3]:
                s.add(
                    db.Mod(
                        id=mid,
                        game=1,
                        name=f"Mod {mid}",
                        size_direct=10,
                        condition=int(mid == 3),
                        public=0,
                        source="local",
                        downloads=0,
                    )
                )
        self.hidden = set()

        async def access(*, mods_ids, check_mode=False, **kw):
            if check_mode:
                return set(mods_ids) - self.hidden
            if self.hidden.intersection(mods_ids):
                raise standarts.ForbiddenError(detail="hidden")
            return True

        yes = SimpleNamespace(value=True)
        self.edit = SimpleNamespace(new_version=yes, tags=yes, dependencies=yes)
        self.enterContext(patch.object(db, "AsyncSessionLocal", self.sessions))
        self.enterContext(patch.object(tools, "access_mods", side_effect=access))
        self.enterContext(
            patch.object(
                tools,
                "access_mod_action",
                AsyncMock(
                    return_value=SimpleNamespace(
                        authenticated=True, owner_id=12, edit=self.edit
                    )
                ),
            )
        )
        self.enterContext(
            patch.object(tools, "access_modpacks", AsyncMock(return_value=True))
        )
        self.enterContext(
            patch.object(
                tools,
                "storage_job_move",
                AsyncMock(
                    return_value=(
                        200,
                        {
                            "direct_bytes": 50,
                            "torrent_bytes": 40,
                            "unpacked_bytes": 120,
                            "content_hash": "a" * 64,
                        },
                        True,
                    )
                ),
            )
        )
        self.enterContext(
            patch.object(versions.mod_events, "enqueue_mod_event", AsyncMock())
        )
        self.enterContext(
            patch.object(api_uploads.config, "TRANSFER_JWT_SECRET", "a" * 48)
        )
        self.enterContext(
            patch.object(
                api_uploads.config, "transfer_jwt_ttl_seconds", return_value=60
            )
        )
        app = FastAPI()
        standarts.install_exception_handlers(app)
        for module in [versions, api_mod_build, api_mod, api_modpack, api_uploads]:
            app.include_router(module.router)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        )
        self.addAsyncCleanup(self.client.aclose)

    async def drop(self):
        async with self.engine.connect() as conn:
            names = await conn.run_sync(lambda c: inspect(c).get_table_names())
            if migration.MARKER in names:
                await conn.run_sync(migration.rollback)
            for table in migration.SOURCE:
                await conn.exec_driver_sql(f"DROP TABLE IF EXISTS {table}")
            await conn.run_sync(db.Base.metadata.drop_all)

    async def call(self, method, path, body=None, status=200):
        response = await self.client.request(method, path, json=body)
        self.assertEqual(response.status_code, status, response.text)
        return response.json()

    async def file(
        self, mid, name, *, before=None, version=None, supersedes=None, publish=True
    ):
        path = f"/mods/{mid}"
        if version is None:

            async def create():
                return await self.call(
                    "POST", path + "/versions", {"name": name, "request_id": name}, 201
                )

            a, b = await asyncio.gather(create(), create())
            self.assertEqual(a, b)
            version = a["id"]
        payload = dict(
            kind="mod_archive",
            mode="create",
            owner_type="mod",
            owner_id=mid,
            format="jar",
            filename=name + ".jar",
            request_id=name,
            version_id=version,
            supersedes_id=supersedes,
        )
        job = await self.call("POST", "/uploads", payload, 201)
        token = api_uploads.parse_qs(api_uploads.urlsplit(job["transfer_url"]).query)[
            "token"
        ][0]
        claims = api_uploads.jwt.decode(
            token,
            "a" * 48,
            algorithms=[tools.TRANSFER_JWT_ALG],
            audience="storage",
            issuer="manager",
        )
        self.assertEqual(claims["target_path"], f"mods/{mid}/builds/{job['id']}")
        self.assertEqual(claims["build_id"], job["build_id"])
        self.assertEqual(claims["pack_format"], "jar")
        replay = await self.call("POST", "/uploads", payload, 201)
        self.assertEqual(job["build_id"], replay["build_id"])
        bid = job["build_id"]
        wrong = await api_uploads._handle_archive_completion(
            SimpleNamespace(url="http://test/"),
            dict(
                mode="create",
                mod_id=mid,
                build_id=bid + 100,
                status="success",
                pack_format="jar",
            ),
            job["id"],
        )
        self.assertEqual(wrong.status_code, 409)
        response = await api_uploads._handle_archive_completion(
            SimpleNamespace(url="http://test/"),
            dict(
                mode="create",
                mod_id=mid,
                build_id=bid,
                status="success",
                pack_format="jar",
            ),
            job["id"],
        )
        self.assertIn(response.status_code, (200, 202))
        public = await self.call("GET", path + "/versions")
        self.assertFalse(
            any(f["id"] == bid for v in public["items"] for f in v["builds"])
        )
        if not publish:
            return version, bid
        await self.call(
            "POST", path + f"/builds/{bid}/publish", {"before_version_id": before}
        )
        return version, bid

    async def test_edit_hidden_composition_never_silently_removes_members(self):
        async with self.engine.begin() as c:
            await c.run_sync(db.Base.metadata.create_all)
        _, original = await self.file(1, "original")
        _, extra = await self.file(2, "extra")
        url = "/modpacks/1/mods"
        first = {"mod_id": 1, "build_id": original}
        second = {"mod_id": 2, "build_id": extra}
        public = await self.call("PUT", url, {"items": [first]})
        draft = await self.call("PUT", url + "?draft=true", {"items": [second]})
        await self.call("PUT", url, {}, status=422)
        self.hidden = {2}
        for path in (url, url + "?draft=true"):
            error = await self.call("PUT", path, {"items": [first]}, status=409)
            self.assertEqual(error["code"], "INACCESSIBLE_MEMBER")
            self.assertNotIn("context", error)
        self.hidden = {1}
        await self.call("PUT", url, {"items": [second]}, status=409)
        self.hidden.clear()
        self.assertEqual(await self.call("GET", url), public)
        self.assertEqual(await self.call("GET", url + "?draft=true"), draft)
        await self.call("PUT", url, {"items": []})

    async def test_read_exact_version_and_build_respects_owner_and_publication(self):
        async with self.engine.begin() as c:
            await c.run_sync(db.Base.metadata.create_all)
        response = await self.client.post(
            "/mods/1/versions", json={"name": "initial", "request_id": "initial"}
        )
        self.assertEqual(response.status_code, 201)
        location = response.headers["location"]
        version = response.json()["id"]
        self.assertEqual(location, f"/mods/1/versions/{version}?editor=true")
        self.assertEqual((await self.call("GET", location))["builds"], [])
        await self.call("GET", location.split("?")[0], status=404)
        _, original = await self.file(1, "first", version=version)
        await self.file(1, "second")
        url = f"/mods/1/builds/{original}"
        updated = await self.call("PATCH", url, {"tag_ids": [1]})
        self.assertEqual(updated.pop("warnings"), [])
        self.assertEqual(updated, await self.call("GET", url))
        self.assertEqual(
            (await self.call("GET", location.split("?")[0]))["builds"], [updated]
        )
        await self.call("GET", f"/mods/2/builds/{original}", status=404)
        await self.call("GET", f"/mods/2/versions/{version}", status=404)
        self.hidden = {1}
        await self.call("GET", url, status=403)
        self.hidden.clear()
        await self.call("POST", url + "/withdraw")
        await self.call("GET", url, status=404)
        self.assertEqual(
            (await self.call("GET", url + "?editor=true"))["status"], "withdrawn"
        )
        self.edit.new_version = SimpleNamespace(
            value=False, reason="deny", reason_code="test"
        )
        await self.call("GET", url + "?editor=true", status=403)

    async def test_editing_tags_cannot_reveal_an_unpublished_file(self):
        async with self.engine.begin() as c:
            await c.run_sync(db.Base.metadata.create_all)
        _, bid = await self.file(1, "draft", publish=False)
        url = f"/mods/1/builds/{bid}"
        self.edit.new_version = SimpleNamespace(
            value=False, reason="deny", reason_code="test"
        )
        await self.call("PATCH", url, {"tag_ids": [1]}, 403)
        self.edit.new_version = SimpleNamespace(value=True)
        self.assertEqual((await self.call("GET", url + "?editor=true"))["tag_ids"], [])

    async def test_cancelled_check_releases_slot_and_stops_search(self):
        started = asyncio.Event()
        budgets = []

        async def hold(session, request, payload, budget, authorized_mods):
            budgets.append(budget)
            started.set()
            await asyncio.Event().wait()

        path = "/mods/build/check"
        selection = dict(game_id=1, build_ids=[])
        with patch.object(api_mod_build, "MAX_ACTIVE", 1):
            with patch.object(api_mod_build, "resolve", hold):
                task = asyncio.create_task(self.client.post(path, json=selection))
                try:
                    await asyncio.wait_for(started.wait(), 2)
                    await self.call("POST", path, selection, 429)
                finally:
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                self.assertEqual(budgets[0].deadline, 0)
            report = await self.call("POST", path, selection)
            self.assertEqual(report["status"], "ok")

    async def test_correction_keeps_modpack_pin_until_explicit_replacement(self):
        async with self.engine.begin() as c:
            await c.run_sync(db.Base.metadata.create_all)
        version, original = await self.file(1, "initial")
        url = "/modpacks/1/mods"
        payload = {"items": [{"mod_id": 1, "build_id": original}]}
        pinned = await self.call("PUT", url, payload)
        _, fixed = await self.file(1, "fixed", version=version, supersedes=original)
        self.assertNotEqual(original, fixed)
        versions = (await self.call("GET", "/mods/1/versions"))["items"]
        self.assertEqual(len(versions), 1)
        files = {f["id"]: f for f in versions[0]["builds"]}
        self.assertEqual(files[fixed]["supersedes_id"], original)
        self.assertEqual(await self.call("GET", url), pinned)
        get_link = "/mods/1/download-url?build_id="
        old = await self.call("POST", get_link + str(original), status=201)
        new = await self.call("POST", get_link + str(fixed), status=201)
        self.assertNotEqual(
            old["download_url"].split("?")[0], new["download_url"].split("?")[0]
        )
        await self.call("POST", f"/mods/1/builds/{original}/withdraw")
        await self.call("POST", get_link + str(original), status=404)
        await self.call("PUT", url, payload, status=404)
        self.assertEqual(await self.call("GET", url), pinned)
        payload["items"][0]["build_id"] = fixed
        updated = await self.call("PUT", url, payload)
        self.assertEqual(updated["items"][0]["build_id"], fixed)

    async def test_simultaneous_releases(self):
        async with self.engine.begin() as c:
            await c.run_sync(db.Base.metadata.create_all)
        await asyncio.gather(self.file(1, "a"), self.file(1, "b"))
        page = await self.call("GET", "/mods/1/versions")
        self.assertEqual([v["version_order"] for v in page["items"]], [2, 1])
        self.assertEqual({v["name"] for v in page["items"]}, {"a", "b"})
        async with self.sessions.begin() as s:
            s.add(
                db.Game(
                    id=2,
                    name="Other",
                    type="game",
                    source="local",
                    mods_downloads=0,
                    mods_count=0,
                )
            )
        with patch.object(tools, "require_game_edit", AsyncMock()):
            await self.call("PATCH", "/mods/1", {"game_id": 2})
        async with self.sessions() as s:
            self.assertEqual(list(await s.scalars(select(db.ModBuild.game_id))), [2, 2])
        self.edit.new_version = SimpleNamespace(value=False)
        await self.call(
            "POST", "/mods/1/versions", {"name": "c", "request_id": "c"}, 403
        )
        await self.call("GET", "/mods/1/versions?editor=true", status=403)

    async def test_api(self):
        async with self.engine.begin() as c:
            await c.run_sync(db.Base.metadata.create_all)
        v1, first = await self.file(1, "v1")
        v3, last = await self.file(1, "v3")
        v2, middle = await self.file(1, "v2", before=v3)
        _, other = await self.file(1, "other", version=v3)
        _, addon = await self.file(2, "addon")
        versions_url = "/mods/1/versions"
        page = await self.call("GET", versions_url + "?limit=1")
        self.assertEqual(
            page["pagination"], {"next": v3, "has_next": True, "page_size": 1}
        )
        next_page = await self.call("GET", versions_url + f"?before_id={v3}")
        self.assertEqual(
            [(v["id"], v["version_order"]) for v in next_page["items"]],
            [(v2, 2), (v1, 1)],
        )
        await self.call("PATCH", versions_url + f"/{v2}", {"name": "99.0"})
        await self.call("PATCH", f"/mods/1/builds/{middle}", {"tag_ids": [1]})
        rule = dict(
            target_mod_id=1,
            kind="required",
            lower_version_id=v1,
            upper_version_id=v3,
            target_build_tag_ids=[1],
            target_load_order="before",
            order_strength="required",
        )
        edit = f"/mods/2/builds/{addon}"
        await self.call("PATCH", edit, {"relations": [rule]})
        await self.call(
            "PATCH",
            edit,
            {"relations": [dict(rule, lower_version_id=v3, upper_version_id=v1)]},
            409,
        )
        report = await self.call(
            "POST",
            "/mods/build/check",
            dict(game_id=1, build_ids=[addon], resolve=True),
        )
        self.assertEqual(report["build_ids"], [middle, addon])
        self.assertEqual(report["status"], "ok")
        url = "/modpacks/1/mods"
        good = dict(
            items=[dict(mod_id=1, build_id=middle), dict(mod_id=2, build_id=addon)]
        )
        bad = dict(items=list(reversed(good["items"])))
        await self.call("PUT", url, good)
        await self.call("PUT", url + "?draft=true", bad)
        await self.call("PUT", url, bad, 409)
        self.assertEqual((await self.call("GET", url))["items"][0]["build_id"], middle)
        self.assertEqual(
            (await self.call("GET", url + "?draft=true"))["items"][0]["build_id"], addon
        )
        filtered = await self.call("GET", versions_url + "?tag_ids=1")
        self.assertEqual([v["id"] for v in filtered["items"]], [v2])
        with patch.object(api_mod_build, "MAX_ROWS", 0):
            limited = await self.call(
                "POST", "/mods/build/check", dict(game_id=1, build_ids=[addon])
            )
            self.assertEqual(limited["status"], "incomplete")
            await self.call("PUT", url, good, 409)
            await self.call("PUT", url + "?draft=true", bad)
        with patch.object(api_mod_build, "MAX_ACTIVE", 0):
            await self.call(
                "POST", "/mods/build/check", dict(game_id=1, build_ids=[addon]), 429
            )
        with patch.object(
            api_mod, "_load_mod_vote_state", AsyncMock(return_value=(None, 0))
        ):
            card = await self.call("GET", "/mods/2?include=builds")
            self.assertEqual(
                card["builds"][0]["relations"][0]["target_build_tag_ids"], [1]
            )
            self.assertNotIn("dependencies", card)
        self.hidden = {1}
        self.assertEqual(len((await self.call("GET", url))["items"]), 1)
        self.assertEqual(
            (await self.call("GET", "/mods/2/versions"))["items"][0]["builds"][0][
                "relations"
            ],
            [],
        )
        hidden = await self.call("GET", "/mods/2/versions?editor=true")
        self.assertEqual(
            hidden["items"][0]["builds"][0]["relations"],
            [{"warning": "INACCESSIBLE_TARGET"}],
        )
        await self.call(
            "POST", "/mods/build/check", dict(game_id=1, build_ids=[middle]), 404
        )
        await self.call("PATCH", edit, {"relations": []}, 409)
        self.hidden.clear()
        # Neither an older file nor a mismatched tag blocks the latest release.
        conflict = dict(target_mod_id=1, kind="conflict", target_build_id=middle)
        await self.call("PATCH", edit, {"relations": [rule, conflict]})
        self.edit.dependencies = SimpleNamespace(
            value=False, reason="deny", reason_code="test"
        )
        await self.call("PATCH", edit, {"relations": []}, 403)
        await self.call("POST", f"/mods/1/download-url?build_id={addon}", status=404)
        download = await self.call(
            "POST", f"/mods/1/download-url?build_id={middle}", status=201
        )
        self.assertIn("mods/1/builds/", download["download_url"])
        self.assertEqual(download["filename"], "v2.jar")
        await self.call("POST", f"/mods/1/builds/{last}/withdraw")
        await self.call("POST", f"/mods/1/download-url?build_id={last}", status=404)
        await self.call("POST", edit + "/withdraw", status=409)
        async with self.sessions() as session:
            data = await api_mod._load_mod_includes_batch(
                session, [await session.get(db.Mod, 1)], {"builds"}, None
            )
            self.assertEqual([b["id"] for b in data[1]["builds"]], [other])
            q = select(db.Mod.id).where(db.Mod.id.in_([1, 2]))
            filtered = api_mod._filter_builds(q, False, {"required": {1}}, {}, set())
            self.assertEqual(list((await session.scalars(filtered))), [2])
            filtered = api_mod._filter_builds(q, False, {}, {}, {1})
            self.assertEqual(set((await session.scalars(filtered))), {1, 2})
        self.edit.dependencies = SimpleNamespace(value=True)
        conflict["target_build_id"] = other
        await self.call("PATCH", edit, {"relations": [conflict]})
        async with self.sessions() as session:
            self.assertEqual(set(await session.scalars(filtered)), {1})
            reverse = api_mod._filter_builds(q, False, {}, {}, {2})
            self.assertEqual(set(await session.scalars(reverse)), {2})

    async def test_offline_migration(self):
        async with self.engine.connect() as c:
            for sql in (
                "CREATE TABLE unity_mods_dependencies(mod_id INT, dependence INT, optional BOOL)",
                "CREATE TABLE unity_mods_conflicts(mod_id INT, conflict INT)",
                "CREATE TABLE modpacks_and_mods(modpack_id INT,mod_id INT,sort_order INT,auto_added BOOL,PRIMARY KEY(modpack_id,mod_id))",
                "INSERT INTO unity_mods_dependencies VALUES (1,2,0)",
                "INSERT INTO unity_mods_conflicts VALUES (2,1)",
                "INSERT INTO modpacks_and_mods VALUES (1,1,0,1)",
            ):
                await c.exec_driver_sql(sql)
            await c.commit()
            with self.assertRaisesRegex(RuntimeError, "No matching rollback state"):
                await c.run_sync(migration.rollback)
            for limit, error in [
                ("members_max", "oversized modpacks"),
                ("rules_max", "too many build rules"),
            ]:
                with patch.object(
                    migration, "LIMITS", wraps=migration.LIMITS
                ) as limits:
                    limits.build = SimpleNamespace(members_max=512, rules_max=256)
                    setattr(limits.build, limit, 0)
                    with self.assertRaisesRegex(RuntimeError, error):
                        await c.run_sync(lambda s: migration.migrate(s, apply=True))
            expected = await c.run_sync(migration.migrate)
            self.assertEqual(expected, dict(versions=2, relations=2, members=1))
            self.assertEqual(
                await c.run_sync(lambda s: migration.migrate(s, apply=True)), expected
            )
            self.assertEqual(await c.scalar(select(db.modpacks_and_mods.c.build_id)), 1)
            self.assertEqual(
                await c.scalar(select(db.ModBuild.file_ref).where(db.ModBuild.id == 1)),
                "mods/1/main.zip",
            )
            with self.assertRaises(RuntimeError):
                await c.run_sync(migration.migrate)
            await c.run_sync(migration.rollback)
            self.assertEqual(
                (await c.exec_driver_sql("SELECT * FROM modpacks_and_mods")).all(),
                [(1, 1, 0, 1)],
            )
            with self.assertRaises(RuntimeError):
                await c.run_sync(db._initialize_catalog)
            await c.run_sync(lambda s: migration.migrate(s, apply=True))
            with self.assertRaises(RuntimeError):
                await c.run_sync(db._initialize_catalog)
            for change in (
                "UPDATE modpacks_and_mods SET sort_order=3",
                "UPDATE mod_build_relations SET kind='optional' WHERE kind='required'",
                "UPDATE mod_build_relations SET severity='unstable' WHERE kind='conflict'",
                "UPDATE mod_builds SET file_ref='moved' WHERE mod_id=1",
            ):
                await c.exec_driver_sql(change)
                with self.assertRaisesRegex(RuntimeError, "Migration mismatch"):
                    await c.run_sync(migration.finalize)
                await c.rollback()
            await c.run_sync(migration.finalize)
            await c.run_sync(db._initialize_catalog)
            with self.assertRaises(RuntimeError):
                await c.run_sync(migration.rollback)
