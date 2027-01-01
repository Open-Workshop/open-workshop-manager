"""Versions, pinned compositions and previous-schema migration on isolated MySQL."""

import asyncio
import os
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI, Response
from migration_scripts import backfill_builds_size_unpacked as backfill
from migration_scripts import catalog_search as index_migration
from migration_scripts import mod_versions as migration
from sqlalchemy import inspect, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from open_workshop_manager import standarts, tools
from open_workshop_manager.app import api_catalog_statistics
from open_workshop_manager.modpacks import api_modpack
from open_workshop_manager.mods import api_mod, api_mod_build, catalog_search, versions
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
        self.delete_right = SimpleNamespace(value=True, reason="deny", reason_code="test")
        self.edit = SimpleNamespace(new_version=yes, tags=yes, dependencies=yes)
        self.enterContext(patch.object(db, "AsyncSessionLocal", self.sessions))
        self.enterContext(patch.object(tools, "access_mods", side_effect=access))
        self.enterContext(
            patch.object(
                tools,
                "access_mod_action",
                AsyncMock(
                    return_value=SimpleNamespace(
                        authenticated=True, owner_id=12, edit=self.edit, delete=self.delete_right, sizes=yes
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
                    side_effect=lambda **kw: (
                        200,
                        {
                            "final_path": kw["type"]+"/"+kw["path"],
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
        app.include_router(api_catalog_statistics.router)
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

    async def edit_build(self, path, *, status=200, **changes):
        async with self.sessions() as s:
            current = await s.get(db.ModBuild, int(path.rsplit("/", 1)[1]))
            revision = current.edit_revision
        result = await self.call("PATCH", path, dict(revision=revision, **changes), status)
        if status != 200:
            return result
        self.assertEqual(result["revision"], revision + 1)
        self.assertEqual(len(result["added_ids"]), len(changes.get("relations", {}).get("add", [])))
        return await self.call("GET", path + "?editor=true")

    async def file(
        self, mid, name, *, before=None, version=None, replace_build=None, publish=True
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
            mode="replace" if replace_build else "create",
            owner_type="mod",
            owner_id=mid,
            format="jar",
            filename=name + ".jar",
            request_id=name,
            version_id=None if replace_build else version,
            build_id=replace_build,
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
        self.assertNotIn("mode", claims)
        self.assertNotIn("update_only", claims)
        self.assertEqual(claims["target_path"], f"mods/{mid}/builds/{job['id']}")
        self.assertEqual(claims["build_id"], job["build_id"])
        self.assertEqual(claims["pack_format"], "jar")
        replay = await self.call("POST", "/uploads", payload, 201)
        self.assertEqual(job["build_id"], replay["build_id"])
        bid = job["build_id"]
        wrong = await api_uploads._handle_archive_completion(
            SimpleNamespace(url="http://test/"),
            dict(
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
                mod_id=mid,
                build_id=bid,
                status="success",
                pack_format="jar",
            ),
            job["id"],
        )
        self.assertIn(response.status_code, (200, 202))
        if replace_build:
            return version, bid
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

    async def test_staging_metadata_survives_upload_without_publishing(self):
        async with self.engine.begin() as c:
            await c.run_sync(db.Base.metadata.create_all)
        version = await self.call(
            "POST", "/mods/1/versions", {"name": "1", "request_id": "edit"}, 201
        )
        job = await self.call(
            "POST", "/uploads",
            dict(kind="mod_archive", mode="create", owner_type="mod", owner_id=1,
                 format="jar", filename="a.jar", request_id="edit", version_id=version["id"]),
            201,
        )
        url = f"/mods/1/builds/{job['build_id']}"
        await self.edit_build(url, status=409, **{"filename": "other.jar"})
        await self.call("DELETE", url, status=409)
        fields = {"tag_ids": {"add": [1]}, "relations": {"add": [{"kind": "required", "target_mod_id": 2}]}}
        denied = SimpleNamespace(value=False, reason="deny", reason_code="test")
        for right, body in (
            ("new_version", {"tag_ids": {"add": [1]}}),
            ("new_version", {"relations": {"remove":[1]}}),
            ("tags", {"tag_ids": {"add": [1]}}),
            ("dependencies", {"relations": {"remove":[1]}}),
        ):
            with self.subTest(right=right, body=body), patch.object(self.edit, right, denied):
                await self.edit_build(url, status=403, **body)
        await self.edit_build(url, status=409, **{"tag_ids": {"add": [999]}})
        updated = await self.edit_build(url, **fields)
        self.assertEqual(updated["status"], "staging")
        self.assertEqual(updated["tag_ids"], [1])
        self.assertEqual(updated["relations"][0]["target_mod_id"], 2)
        await self.call("POST", url + "/publish", {}, 409)
        await self.call("GET", url, status=404)
        tools.storage_job_move.assert_not_awaited()
        response = await api_uploads._handle_archive_completion(
            SimpleNamespace(url="http://test/"),
            dict(mod_id=1, build_id=job["build_id"], status="success", pack_format="jar"),
            job["id"],
        )
        self.assertEqual(response.status_code, 200)
        draft = await self.call("GET", url + "?editor=true")
        self.assertEqual(draft["status"], "draft")
        self.assertEqual(draft["tag_ids"], updated["tag_ids"])
        self.assertEqual(draft["relations"], updated["relations"])
        await self.call("GET", url, status=404)

    async def test_storage_expiry_preserves_only_configured_builds(self):
        from open_workshop_manager import main

        async with self.engine.begin() as c:
            await c.run_sync(db.Base.metadata.create_all)
        version = await self.call(
            "POST", "/mods/3/versions", {"name": "1", "request_id": "expiry"}, 201
        )
        cases = [{"tag_ids": {"add": [1]}}, {"relations": {"add": [{"kind": "required", "target_mod_id": 2}]}}, {}]
        jobs = []
        for i, body in enumerate(cases):
            job = await self.call(
                "POST", "/uploads",
                dict(kind="mod_archive", mode="create", owner_type="mod", owner_id=3,
                     format="jar", filename=f"{i}.jar", request_id=str(i), version_id=version["id"]),
                201,
            )
            jobs.append(job)
            if body:
                await self.edit_build(f"/mods/3/builds/{job['build_id']}", **body)
        async with self.sessions.begin() as s:
            old = datetime(2020, 1, 1)
            (await s.get(db.Mod, 3)).date_creation = old
            for job in jobs:
                (await s.get(db.UploadJob, job["id"])).expires_at = old
        with patch.object(tools, "storage_retire_abandoned_job", AsyncMock(return_value=False)) as retire:
            await main._retire_abandoned_upload_jobs_once()
            await main._cleanup_expired_upload_jobs_once()
            self.assertEqual(retire.await_count, len(jobs))
            async with self.sessions() as s:
                for job in jobs:
                    self.assertEqual((await s.get(db.UploadJob, job["id"])).status, "created")
            retire.return_value = True
            await main._retire_abandoned_upload_jobs_once()
            await main._cleanup_expired_upload_jobs_once()
            await main._cleanup_stale_mods_once()
            await main._cleanup_expired_upload_jobs_once()
            retire.reset_mock()
            items = (await self.call("GET", "/mods/3/uploads"))["items"]
            self.assertEqual({item["id"] for item in items}, {j["id"] for j in jobs[:2]})
            self.assertTrue(all(item["state"] == "expired" for item in items))
            await self.call("GET", f"/mods/3/builds/{jobs[2]['build_id']}?editor=true", status=404)
            for job, fields in zip(jobs[:2], cases):
                path = f"/uploads/{job['id']}"
                await self.call("POST", path + "/credential", status=409)
                restarted = await self.call("POST", path + "/restart")
                self.assertEqual(restarted["build_id"], job["build_id"])
                self.assertEqual(restarted["status"], "created")
                self.assertNotEqual(restarted["id"], job["id"])
                detail = await self.call("GET", f"/mods/3/builds/{job['build_id']}?editor=true")
                if "tag_ids" in fields:
                    self.assertEqual(detail["tag_ids"], [1])
                else:
                    self.assertEqual(detail["relations"][0]["target_mod_id"], 2)
            retire.assert_not_awaited()

    async def test_cancel_archive(self):
        async with self.engine.begin() as c:
            await c.run_sync(db.Base.metadata.create_all)
        version, published = await self.file(1, "stable")
        before = await self.call("GET", "/mods/1/versions")
        for mode in ("create", "replace"):
            job = await self.call("POST", "/uploads", dict(
                kind="mod_archive", mode=mode, owner_type="mod", owner_id=1, format="jar",
                filename="cancel.jar", request_id=mode,
                **({"build_id": published} if mode == "replace" else {"version_id": version}),
            ), 201)
            path = f"/uploads/{job['id']}"
            with patch.object(tools, "storage_cancel_upload", AsyncMock()) as cancel:
                self.edit.new_version.value = False
                await self.call("DELETE", path, status=403)
                cancel.assert_not_called()
                self.edit.new_version.value = True
                cancel.return_value = None
                await self.call("DELETE", path, status=503)
                cancel.return_value = False
                await self.call("DELETE", path, status=409)
                for state in ("queued", "processing", "finalizing"):
                    progress = dict(state=state, bytes=123, total=123)
                    with patch.object(tools, "storage_upload_progress", AsyncMock(return_value=progress)):
                        self.assertEqual((await self.call("GET", path))["progress"]["state"], state)
                cancel.return_value = True
                self.assertEqual((await self.client.delete(path)).status_code, 204)
                cancel.assert_awaited_with(job["id"])
                await self.call("GET", path, status=404)
            self.assertEqual((await self.call("GET", "/mods/1/uploads"))["items"], [])
            self.assertEqual(await self.call("GET", "/mods/1/versions"), before)

    async def test_resume_build_upload(self):
        async with self.engine.begin() as c:
            await c.run_sync(db.Base.metadata.create_all)
        version = await self.call("POST", "/mods/1/versions", {"name":"1", "request_id":"r"}, 201)
        payload = dict(kind="mod_archive", mode="create", owner_type="mod", owner_id=1,
                       format="jar", filename="a.jar", request_id="r", version_id=version["id"])
        job = await self.call("POST", "/uploads", payload, 201)
        path = f"/uploads/{job['id']}"
        progress = AsyncMock(return_value={"state":"paused", "bytes":1024, "total":2048, "resume_seconds":1234})
        retire = AsyncMock(return_value=True)
        with patch.object(tools, "storage_upload_progress", progress), patch.object(
            tools, "storage_retire_abandoned_job", retire
        ):
            self.edit.new_version.value = False
            await self.call("GET", "/mods/1/uploads", status=403)
            await self.call("POST", path + "/credential", status=403)
            await self.call("POST", path + "/restart", status=403)
            progress.assert_not_called()
            self.edit.new_version.value = True
            self.assertEqual((await self.call("GET", "/mods/2/uploads"))["items"], [])
            await self.call("GET", "/mods/1/uploads?page_size=0", status=422)
            empty = await self.call("GET", "/mods/1/uploads?page=1&page_size=1")
            self.assertEqual(empty["items"], [])
            self.assertEqual(empty["pagination"]["total"], 1)
            progress.assert_not_called()
            info = await self.call("GET", "/mods/1/uploads")
            self.assertEqual(info["items"], [dict(id=job["id"], build_id=job["build_id"], mode="create",
                                         filename="a.jar", state="paused", bytes=1024, total=2048, resume_seconds=1234)])
            renewed = await self.call("POST", path + "/credential")
            self.assertEqual(renewed["id"], job["id"])
            error = await self.call("POST", path + "/restart", status=409)
            self.assertEqual(error["code"], "UPLOAD_NOT_EXPIRED")
            work = dict(phase="checking_jar", attempt=2, elapsed_seconds=17, processed_bytes=9000, files=3)
            progress.return_value = dict(state="processing", bytes=2048, total=2048, work=work)
            self.assertEqual((await self.call("GET", path))["progress"]["work"], work)
            self.assertEqual((await self.call("GET", "/mods/1/uploads"))["items"][0]["work"], work)
            work = dict(phase="storing", attempt=2, elapsed_seconds=19, verified_bytes=0, write_bytes=3000, files=3)
            progress.return_value = dict(state="processing", bytes=2048, total=2048, work=work)
            self.assertEqual((await self.call("GET", path))["progress"]["work"], work)
            work["verified_bytes"] = 2500
            self.assertEqual((await self.call("GET", "/mods/1/uploads"))["items"][0]["work"], work)
            work["verified_bytes"] = 3001
            self.assertEqual((await self.call("GET", path))["progress"]["state"], "unavailable")
            progress.return_value = {"state": "paused", "bytes": 200, "total": 100}
            info = await self.call("GET", "/mods/1/uploads")
            self.assertEqual(info["items"][0]["state"], "unavailable")
            progress.return_value = None
            error = await self.call("POST", path + "/restart", status=503)
            self.assertEqual(error["code"], "STORAGE_UNAVAILABLE")
            retire.assert_not_called()
            progress.return_value = {"state":"expired", "bytes":0, "total":2048}
            restarted = await self.call("POST", path + "/restart")
            retire.assert_awaited_once_with(job["id"])
            self.assertNotEqual(restarted["id"], job["id"])
            self.assertEqual(restarted["build_id"], job["build_id"])
            replay = await self.call("POST", "/uploads", payload, 201)
            self.assertEqual(restarted["id"], replay["id"])

    async def test_edit_hidden_composition_never_silently_removes_members(self):
        async with self.engine.begin() as c:
            await c.run_sync(db.Base.metadata.create_all)
        _, original = await self.file(1, "original")
        _, extra = await self.file(2, "extra")
        url = "/modpacks/1/mods"
        first = {"mod_id": 1, "build_id": original}
        second = {"mod_id": 2, "build_id": extra}
        public = await self.call("PATCH", url, dict(revision=0, add=[first]))
        draft = await self.call("PATCH", url + "?draft=true", dict(revision=1, add=[second], remove=[1]))
        await self.call("PATCH", url, {}, status=422)
        self.hidden = {2}
        for path, changes in [(url, dict(update=[dict(mod_id=1, auto_added=True)])),
                              (url + "?draft=true", dict(add=[first], remove=[2]))]:
            error = await self.call("PATCH", path, dict(revision=2, **changes), status=409)
            self.assertEqual(error["code"], "INACCESSIBLE_MEMBER")
            self.assertNotIn("context", error)
        self.hidden = {1}
        await self.call("PATCH", url, dict(revision=2, remove=[1], add=[second]), status=409)
        self.hidden.clear()
        self.assertEqual(await self.call("GET", url), dict(public, revision=2))
        self.assertEqual(await self.call("GET", url + "?draft=true"), draft)
        await self.call("PATCH", url, dict(revision=2, remove=[1]))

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
        updated = await self.edit_build(url, **{"tag_ids": {"add": [1]}})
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
        await self.edit_build(url, status=403, **{"tag_ids": {"add": [1]}})
        self.edit.new_version = SimpleNamespace(value=True)
        self.assertEqual((await self.call("GET", url + "?editor=true"))["tag_ids"], [])

    async def test_single_changes_and_stale_tabs(self):
        async with self.engine.begin() as c:
            await c.run_sync(db.Base.metadata.create_all)
        _, a = await self.file(1, "one")
        _, b = await self.file(2, "two")
        async with self.sessions.begin() as s:
            (await s.get(db.Mod, 3)).condition = 0
        _, c = await self.file(3, "three")
        pack = "/modpacks/1/mods"
        path = f"/mods/1/builds/{a}"
        other = f"/mods/2/builds/{b}"
        pins = [dict(mod_id=1, build_id=a), dict(mod_id=2, build_id=b)]
        await self.call("PUT", pack, dict(items=pins), 405)
        await self.call("PATCH", pack, dict(revision=0, items=pins), 422)
        await self.call("PATCH", path, dict(revision=0, relations=[]), 422)
        await self.call("PATCH", path, dict(revision=0, tag_ids=[1]), 422)
        rule = dict(kind="required", target_mod_id=2, target_load_order="after", order_strength="required")
        out = await self.call("PATCH", path, dict(revision=0, relations=dict(add=[rule]),tag_ids=dict(add=[1])))
        rid, = out["added_ids"]
        await self.call("PATCH", path, dict(revision=0, relations=dict(remove=[rid])), 409)
        await self.call("PATCH", other, dict(revision=0, relations=dict(remove=[rid])), 409)
        await self.call("PATCH", path, dict(revision=1, relations=dict(add=[rule]),tag_ids=dict(remove=[1])), 409)
        self.assertEqual((await self.call("GET", path))["tag_ids"], [1])
        await self.call("PATCH", pack, dict(revision=0, add=pins))
        await self.call("PATCH", pack, dict(revision=1, remove=[2]), 409)
        await self.call("PATCH", pack, dict(revision=1, update=[dict(mod_id=2,sort_order=0)]), 409)
        await self.call("PATCH", pack, dict(revision=1, update=[dict(mod_id=2,auto_added=True)]))
        await self.call("PATCH", pack, dict(revision=1, remove=[1]), 409)
        new = dict(mod_id=3, build_id=c, sort_order=1)
        with patch.object(api_mod_build, "solve", wraps=api_mod_build.solve) as solve:
            result = await self.call("PATCH", pack, dict(revision=2, add=[new]))
            self.assertFalse(any(solve.call_args.args[3].values()))
        self.assertEqual([i["mod_id"] for i in result["items"]], [1,3,2])
        await self.edit_build(path, relations=dict(update=[dict(id=rid,kind="conflict",target_load_order=None,order_strength=None)]))
        await self.call("PATCH", pack, dict(revision=3,remove=[3]), 409)
        await self.edit_build(path, relations=dict(remove=[rid]))
        await self.call("PATCH", pack, dict(revision=3,remove=[3]))

    async def test_cancelled_check_releases_slot_and_stops_search(self):
        started = asyncio.Event()
        budgets = []

        async def hold(session, request, payload, budget, authorized_mods, affected=None):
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

    async def test_rename_keeps_object_and_rechecks_state_and_rights(self):
        async with self.engine.begin() as c:
            await c.run_sync(db.Base.metadata.create_all)
        _, bid = await self.file(1, "initial", publish=False)
        path = f"/mods/1/builds/{bid}"
        await self.edit_build(path, **{"filename": "draft.jar"})
        await self.call("POST", path + "/publish", {})
        link = f"/mods/1/download-url?build_id={bid}"
        old = await self.call("POST", link, status=201)
        self.assertNotIn("filename", old)
        self.assertNotIn("?", old["download_url"])
        before = await self.call("GET", path)
        self.assertEqual(before["filename"], "draft.jar")
        denied = SimpleNamespace(value=False, reason="deny", reason_code="test")
        with patch.object(self.edit, "new_version", denied):
            await self.edit_build(path, status=403, **{"filename": "bad.jar", "tag_ids": {"add": [1]}})
        for name in ("../a.jar", "a\\b.jar", "a\nb.jar", ".jar", ".a.jar", " .jar", "a.exe"):
            await self.edit_build(path, status=422, **{"filename": name})
        await self.edit_build(path, status=409, **{"filename": "a.zip"})
        await self.edit_build(path, status=409, **{"filename": "bad.jar", "tag_ids": {"add": [999]}})
        await self.edit_build(path, status=422, **{"file_ref": "x", "filename": "a.jar"})
        self.assertEqual(await self.call("GET", path), before)
        url = "/modpacks/1/mods"
        await self.call("PATCH", url, {"revision":0, "add": [{"mod_id": 1, "build_id": bid}]})
        name = "Мод 1.2.jar"
        await self.edit_build(path, **{"filename": name})
        self.assertEqual(await self.call("GET", path), dict(before, filename=name, edit_revision=before["edit_revision"] + 1))
        self.assertEqual((await self.call("GET", url))["items"][0]["filename"], name)
        self.assertEqual(await self.call("POST", link, status=201), old)
        ref = old["download_url"].split("/archive/")[1]
        resolved = await self.call("POST", "/mods/1/resolve-file", {"file_ref": ref})
        self.assertEqual(resolved, {"filename": name, "pack_format": "jar"})
        await self.call(
            "POST", "/mods/1/resolve-file", {"file_ref": ref, "filename": "fake.jar"}, 422
        )
        await self.call("POST", "/mods/2/resolve-file", {"file_ref": ref}, 404)
        await self.edit_build(f"/mods/2/builds/{bid}", status=404, **{"filename": "bad.jar"})
        await self.call(
            "POST", "/uploads",
            dict(kind="mod_archive", mode="replace", owner_type="mod", owner_id=1,
                 format="zip", filename="fake.jar", request_id="wrongformat", build_id=bid),
            400,
        )
        job = await self.call(
            "POST", "/uploads",
            dict(kind="mod_archive", mode="replace", owner_type="mod", owner_id=1,
                 format="jar", filename="next.jar", request_id="replacement", build_id=bid),
            201,
        )
        await self.edit_build(path, status=409, **{"filename": "late.jar"})
        await self.call("DELETE", path, status=409)
        await self.call("POST", path + "/withdraw", status=409)
        with patch.object(tools, "storage_cancel_upload", AsyncMock(return_value=True)):
            self.assertEqual((await self.client.delete("/uploads/" + job["id"])).status_code, 204)
        await self.file(1, "other")
        await self.call("POST", path + "/withdraw")
        renamed = await self.edit_build(path, **{"filename": "hidden.jar"})
        self.assertEqual(renamed["filename"], "hidden.jar")
        self.assertEqual(renamed["status"], "withdrawn")

    async def test_edit_withdrawn_build_keeps_it_hidden_and_checks_each_permission(
        self,
    ):
        async with self.engine.begin() as c:
            await c.run_sync(db.Base.metadata.create_all)
        await self.file(1, "stable")
        _, bid = await self.file(1, "offline")
        _, target = await self.file(2, "library")
        path = f"/mods/1/builds/{bid}"
        first = await self.call("GET", path)
        await self.call("POST", path + "/withdraw")
        snapshot = await self.call("GET", "/mods/1/versions")
        fields = dict(
            filename="updated.jar",
            tag_ids={"add":[1]},
            relations={"add":[dict(kind="required", target_mod_id=2, target_build_id=target)]},
        )
        denied = SimpleNamespace(value=False, reason="deny", reason_code="test")
        for right, body in (
            ("new_version", {"tag_ids": {"add": [1]}}),
            ("new_version", {"relations": {"remove":[1]}}),
            ("new_version", {"filename": "other.jar"}),
            ("tags", fields),
            ("dependencies", fields),
        ):
            with self.subTest(right=right), patch.object(self.edit, right, denied):
                await self.edit_build(path, status=403, **body)
        unchanged = await self.call("GET", path + "?editor=true")
        self.assertEqual(unchanged, dict(first, status="withdrawn"))
        await self.edit_build(path, status=409, **{"filename": "wrong.zip"})
        updated = await self.edit_build(path, **fields)
        self.assertEqual(updated["status"], "withdrawn")
        self.assertEqual(updated["filename"], "updated.jar")
        self.assertEqual(updated["relations"][0]["target_build_id"], target)
        self.assertEqual(updated["tag_ids"], [1])
        self.assertEqual(updated, await self.call("GET", path + "?editor=true"))
        self.assertEqual(snapshot, await self.call("GET", "/mods/1/versions"))
        await self.call("GET", path, status=404)
        await self.call("POST", f"/mods/1/download-url?build_id={bid}", status=404)
        await self.call("POST", path + "/publish", {})
        self.assertEqual(
            await self.call("GET", path), dict(updated, status="published")
        )

    async def test_withdrawn_replacement_can_resume_or_cancel_without_publication(self):
        async with self.engine.begin() as c:
            await c.run_sync(db.Base.metadata.create_all)
        await self.file(1, "live")
        vid, bid = await self.file(1, "offline")
        path = f"/mods/1/builds/{bid}"
        await self.call("POST", path + "/withdraw")
        old = await self.call("GET", path + "?editor=true")
        versions.mod_events.enqueue_mod_event.reset_mock()
        payload = dict(
            kind="mod_archive",
            mode="replace",
            owner_type="mod",
            owner_id=1,
            format="jar",
            filename="paused.jar",
            request_id="paused",
            build_id=bid,
        )
        denied = SimpleNamespace(value=False, reason="deny", reason_code="test")
        with patch.object(self.edit, "new_version", denied):
            await self.call("POST", "/uploads", payload, 403)
        job = await self.call("POST", "/uploads", payload, 201)
        route = f"/uploads/{job['id']}"
        paused = dict(state="paused", bytes=100, total=200, resume_seconds=120)
        with patch.object(
            tools, "storage_upload_progress", AsyncMock(return_value=paused)
        ):
            (item,) = (await self.call("GET", "/mods/1/uploads"))["items"]
            self.assertEqual((item["id"], item["mode"]), (job["id"], "replace"))
            await self.call("POST", route + "/credential")
        err = await self.call("POST", path + "/publish", {}, 409)
        self.assertEqual(err["code"], "UPLOAD_IN_PROGRESS")
        await self.edit_build(path, status=409, **{"filename": "other.jar"})
        with patch.object(tools, "storage_cancel_upload", AsyncMock(return_value=True)):
            self.assertEqual((await self.client.delete(route)).status_code, 204)
        self.assertEqual(await self.call("GET", path + "?editor=true"), old)
        await self.file(1, "replacement", version=vid, replace_build=bid)
        versions.mod_events.enqueue_mod_event.assert_not_awaited()
        current = await self.call("GET", path + "?editor=true")
        self.assertEqual(current["status"], "withdrawn")
        self.assertEqual(current["filename"], "replacement.jar")
        self.assertEqual(current["published_at"], old["published_at"])
        self.assertTrue(current["file_replaced_at"])
        await self.call("GET", path, status=404)
        await self.call("POST", f"/mods/1/download-url?build_id={bid}", status=404)
        await self.call("POST", path + "/publish", {})
        self.assertEqual(
            await self.call("GET", path), dict(current, status="published")
        )
        await self.call("POST", f"/mods/1/download-url?build_id={bid}", status=201)

    async def test_republish_restores_original_file_position_and_pins(self):
        async with self.engine.begin() as c:
            await c.run_sync(db.Base.metadata.create_all)
        vid, bid = await self.file(1, "older")
        _, newer = await self.file(1, "newer")
        path = f"/mods/1/builds/{bid}"
        await self.edit_build(path, **{"tag_ids": {"add": [1]}})
        versions = await self.call("GET", "/mods/1/versions")
        pack = "/modpacks/1/mods"
        pinned = await self.call(
            "PATCH", pack, {"revision":0, "add": [{"mod_id": 1, "build_id": bid}]}
        )
        draft = {"revision":1, "update": [{"mod_id": 1, "build_id": newer}]}
        pinned["revision"] = (await self.call("PATCH", pack + "?draft=true", draft))["revision"]
        for key in (bid, newer):
            err = await self.call("DELETE", f"/mods/1/builds/{key}", status=409)
            self.assertEqual(err["code"], "BUILD_PINNED")
        link = await self.call(
            "POST", f"/mods/1/download-url?build_id={bid}", status=201
        )
        ref = link["download_url"].split("/archive/")[1].split("?")[0]
        before = await self.call("GET", path)
        await self.call("POST", path + "/withdraw")
        await self.call("GET", path, status=404)
        await self.call("GET", f"/mods/1/versions/{vid}", status=404)
        (unavailable,) = (await self.call("GET", pack))["items"]
        self.assertEqual(unavailable["build_id"], bid)
        self.assertFalse(unavailable["available"])
        self.assertTrue(
            {"filename", "version_name", "size_direct"}.isdisjoint(unavailable)
        )
        await self.call("POST", "/mods/1/resolve-file", {"file_ref": ref}, 404)
        await self.call("DELETE", path, status=409)
        self.edit.new_version.value = False
        await self.call("POST", path + "/publish", {}, 403)
        self.edit.new_version.value = True
        for _ in range(2):
            restored = await self.call("POST", path + "/publish", {})
            self.assertEqual(restored["id"], bid)
            self.assertEqual(await self.call("GET", path), before)
        await self.call("POST", "/mods/1/resolve-file", {"file_ref": ref})
        self.assertEqual(await self.call("GET", pack), pinned)
        self.assertTrue(pinned["items"][0]["available"])
        await self.call("POST", f"/mods/1/builds/{newer}/withdraw")
        saved = await self.call("GET", pack + "?draft=true")
        self.assertFalse(saved["items"][0]["available"])
        await self.call("POST", f"/mods/1/builds/{newer}/publish", {})
        self.assertEqual(await self.call("GET", "/mods/1/versions"), versions)
        async with self.sessions() as session:
            self.assertIsNone(await session.scalar(select(db.ModFileDeletion)))

    async def test_permanent_delete_checks_rights_and_cleanup(self):
        async with self.engine.begin() as c:
            await c.run_sync(db.Base.metadata.create_all)
        vid, first = await self.file(1, "stable")
        _, bid = await self.file(1, "chosen", version=vid)
        path = f"/mods/1/builds/{bid}"
        await self.call("DELETE", f"/mods/2/builds/{bid}", status=404)
        self.delete_right.value = False
        await self.call("DELETE", path, status=403)
        self.delete_right.value = True
        await self.edit_build(path, **{"tag_ids": {"add": [1]}})
        async with self.sessions() as session:
            ref = (await session.get(db.ModBuild, bid)).file_ref
        self.assertEqual((await self.client.delete(path)).status_code, 204)
        await self.call("DELETE", path, status=404)
        await self.call("GET", path + "?editor=true", status=404)
        await self.call("POST", path + "/publish", {}, 404)
        err = await self.call("DELETE", f"/mods/1/builds/{first}", status=409)
        self.assertEqual(err["code"], "LAST_PUBLISHED_BUILD")
        async with self.engine.connect() as c:
            self.assertEqual(await c.run_sync(index_migration.verify), 1)
        await self.call("GET", f"/mods/1/builds/{first}")
        async with self.sessions() as session:
            (job,) = (await session.scalars(select(db.ModFileDeletion))).all()
            self.assertEqual((job.kind, job.path), ("jar", ref))
            self.assertIsNone(await session.scalar(select(db.build_tags)))
        for published in (True, False):
            version, other = await self.file(1, f"extra{published}", publish=published)
            url = f"/mods/1/builds/{other}"
            if published:
                await self.call("POST", url + "/withdraw")
            self.assertEqual((await self.client.delete(url)).status_code, 204)
            await self.call(
                "GET", f"/mods/1/versions/{version}?editor=true", status=404
            )

    async def test_concurrent_deletions_leave_a_downloadable_file(self):
        async with self.engine.begin() as c:
            await c.run_sync(db.Base.metadata.create_all)
        _, first = await self.file(1, "one")
        _, second = await self.file(1, "two")
        replies = await asyncio.gather(
            *(self.client.delete(f"/mods/1/builds/{bid}") for bid in (first, second))
        )
        self.assertEqual(sorted(r.status_code for r in replies), [204, 409])
        survivor = first if replies[0].status_code == 409 else second
        await self.call("POST", f"/mods/1/download-url?build_id={survivor}", status=201)
        async with self.sessions() as session:
            self.assertEqual(
                len((await session.scalars(select(db.ModFileDeletion))).all()), 1
            )

    async def test_delete_checks_exact_boundaries_and_last_matching_file(self):
        async with self.engine.begin() as c:
            await c.run_sync(db.Base.metadata.create_all)
        vid, bid = await self.file(1, "first")
        _, alt = await self.file(1, "other")
        _, addon = await self.file(2, "addon")
        path = f"/mods/1/builds/{bid}"
        edit = f"/mods/2/builds/{addon}"
        await self.edit_build(path, **{"tag_ids": {"add": [1]}})
        for criteria, code in (
            ({"target_build_id": bid}, "BUILD_REFERENCED"),
            ({"lower_version_id": vid}, "BUILD_REFERENCED"),
            ({"target_build_tag_ids": [1]}, "BUILD_DEPENDENCY"),
        ):
            rule = dict(target_mod_id=1, kind="required", **criteria)
            old = (await self.call("GET", edit))["relations"]
            if old:
                change = dict(id=old[0]["id"], target_build_id=None, lower_version_id=rule.get("lower_version_id"))
                if "target_build_tag_ids" in rule:
                    change["target_build_tag_ids"] = {"add":[1]}
                await self.edit_build(edit, relations={"update":[change]})
            else:
                await self.edit_build(edit, relations={"add":[rule]})
            err = await self.call("DELETE", path, status=409)
            self.assertEqual(err["code"], code)
        await self.call("POST", path + "/withdraw")
        await self.call("DELETE", path, status=409)
        await self.edit_build(f"/mods/1/builds/{alt}", **{"tag_ids": {"add": [1]}})
        self.assertEqual((await self.client.delete(path)).status_code, 204)
        await self.call("GET", edit)

    async def test_replace_preserves_identity_and_retires_old_file(self):
        async with self.engine.begin() as c:
            await c.run_sync(db.Base.metadata.create_all)
        version, original = await self.file(1, "initial")
        url = "/modpacks/1/mods"
        payload = {"revision":0, "add": [{"mod_id": 1, "build_id": original}]}
        pinned = await self.call("PATCH", url, payload)
        get_link = f"/mods/1/download-url?build_id={original}"
        old = await self.call("POST", get_link, status=201)
        first = await self.call("GET", f"/mods/1/builds/{original}")
        self.assertIsNone(first.get("file_replaced_at"))
        async with self.sessions.begin() as s:
            (await s.get(db.ModBuild, original)).size_direct = 99
            await catalog_search.refresh(s, 1)
        _, fixed = await self.file(1, "fixed", version=version, replace_build=original)
        async with self.engine.connect() as c:
            self.assertEqual(await c.run_sync(index_migration.verify), 1)
            self.assertEqual(await c.scalar(select(db.search_builds.c.size_direct)), 50)
        self.assertEqual(original, fixed)
        versions = (await self.call("GET", "/mods/1/versions"))["items"]
        self.assertEqual(len(versions), 1)
        file, = versions[0]["builds"]
        self.assertEqual(file["published_at"], first["published_at"])
        self.assertTrue(file["file_replaced_at"])
        self.assertEqual(file["filename"], "fixed.jar")
        self.assertEqual(pinned["items"][0]["filename"], "initial.jar")
        pinned["items"][0]["filename"] = "fixed.jar"
        self.assertEqual(await self.call("GET", url), pinned)
        new = await self.call("POST", get_link, status=201)
        self.assertNotEqual(old["download_url"].split("?")[0], new["download_url"].split("?")[0])
        for item, status in [(old,404),(new,200)]:
            ref = item["download_url"].split("/archive/")[1].split("?")[0]
            await self.call("POST", "/mods/1/resolve-file", {"file_ref": ref}, status)

    async def test_simultaneous_releases(self):
        async with self.engine.begin() as c:
            await c.run_sync(db.Base.metadata.create_all)
        await asyncio.gather(self.file(1, "a"), self.file(1, "b"))
        async with self.engine.connect() as c:
            self.assertEqual(await c.run_sync(index_migration.verify), 1)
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
        await self.edit_build(f"/mods/1/builds/{middle}", **{"tag_ids": {"add": [1]}})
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
        rid = (await self.edit_build(edit, relations=dict(add=[rule])))["relations"][0]["id"]
        await self.call(
            "PATCH",
            edit,
            {"revision":1,"relations": dict(update=[dict(id=rid,lower_version_id=v3, upper_version_id=v1)])},
            409,
        )
        report = await self.call(
            "POST",
            "/mods/build/check",
            dict(game_id=1, build_ids=[addon], resolve=True),
        )
        self.assertEqual(report["build_ids"], [middle, addon])
        self.assertEqual([node["tag_ids"] for node in report["nodes"]], [[1], []])
        self.assertEqual([tag["id"] for tag in report["tags"]], [1])
        self.assertEqual(report["status"], "ok")
        url = "/modpacks/1/mods"
        good = [dict(mod_id=1, build_id=middle), dict(mod_id=2, build_id=addon)]
        bad = dict(update=[dict(mod_id=2,sort_order=0)])
        await self.call("PATCH", url, dict(revision=0, add=good))
        await self.call("PATCH", url + "?draft=true", dict(revision=1, **bad))
        await self.call("PATCH", url, dict(revision=2, **bad), 409)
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
            await self.call("PATCH", url, dict(revision=2, update=[dict(mod_id=1,auto_added=True)]), 409)
            await self.call("PATCH", url + "?draft=true", dict(revision=2, **bad))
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
            relation = card["builds"][0]["relations"][0]
            self.assertEqual((relation["lower_version_name"], relation["upper_version_name"]), ("v1", "v3"))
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
        await self.edit_build(edit, relations=dict(remove=[rid]),status=409)
        self.hidden.clear()
        # Neither an older file nor a mismatched tag blocks the latest release.
        conflict = dict(target_mod_id=1, kind="conflict", target_build_id=middle)
        cid = (await self.edit_build(edit,relations=dict(add=[conflict])))["relations"][-1]["id"]
        self.edit.dependencies = SimpleNamespace(
            value=False, reason="deny", reason_code="test"
        )
        await self.edit_build(edit, relations=dict(remove=[rid]),status=403)
        await self.call("POST", f"/mods/1/download-url?build_id={addon}", status=404)
        download = await self.call(
            "POST", f"/mods/1/download-url?build_id={middle}", status=201
        )
        self.assertIn("mods/1/builds/", download["download_url"])
        self.assertNotIn("filename", download)
        await self.call("POST", f"/mods/1/builds/{last}/withdraw")
        await self.call("POST", f"/mods/1/download-url?build_id={last}", status=404)
        await self.call("POST", edit + "/withdraw", status=409)
        async with self.sessions() as session:
            data = await api_mod._load_mod_includes_batch(
                session, [await session.get(db.Mod, 1)], {"builds"}, None
            )
            self.assertEqual([b["id"] for b in data[1]["builds"]], [other])
            q = select(db.Mod.id).where(db.Mod.id.in_([1, 2]))
            filtered = catalog_search.filter_mods(q, False, {"required": {1}}, {}, set())
            self.assertEqual(list((await session.scalars(filtered))), [2])
            filtered = catalog_search.filter_mods(q, False, {}, {}, {1})
            self.assertEqual(set((await session.scalars(filtered))), {1, 2})
        self.edit.dependencies = SimpleNamespace(value=True)
        conflict["target_build_id"] = other
        await self.edit_build(edit,relations=dict(remove=[rid],update=[dict(conflict,id=cid)]))
        async with self.sessions() as session:
            self.assertEqual(set(await session.scalars(filtered)), {1})
            reverse = catalog_search.filter_mods(q, False, {}, {}, {2})
            self.assertEqual(set(await session.scalars(reverse)), {2})

    async def test_build_picker_and_card_agree_when_draft_published_last(self):
        async with self.engine.begin() as c:
            await c.run_sync(db.Base.metadata.create_all)
        version, earlier = await self.file(1, "first")
        _, later = await self.file(1, "second", version=version)
        async with self.sessions.begin() as session:
            for bid, day in [(earlier, 2), (later, 1)]:
                build = await session.get(db.ModBuild, bid)
                build.published_at = datetime(2026, 1, day)
            await catalog_search.refresh(session, 1)
        with patch.object(
            api_mod, "_load_mod_vote_state", AsyncMock(return_value=(None, 0))
        ):
            card = await self.call("GET", "/mods/1?include=builds")
        versions = await self.call("GET", "/mods/1/versions")
        self.assertEqual(card["build_id"], earlier)
        release = await self.call("GET", f"/mods/1/versions/{version}")
        for view in (card, versions["items"][0], release):
            self.assertEqual(view["builds"][0]["id"], earlier)

    async def test_mod_sizes_require_the_specific_right_and_exclude_staging(self):
        async with self.engine.begin() as c:
            await c.run_sync(db.Base.metadata.create_all)
        version, _ = await self.file(1, "stable")
        _, bid = await self.file(1, "withdrawn")
        await self.call("POST", f"/mods/1/builds/{bid}/withdraw")
        await self.file(1, "draft", publish=False)
        await self.file(2, "other")
        await self.call(
            "POST",
            "/uploads",
            dict(
                kind="mod_archive",
                mode="create",
                owner_type="mod",
                owner_id=1,
                version_id=version,
                format="jar",
                filename="pending.jar",
                request_id="pending",
            ),
            201,
        )
        route = "/mods/1/sizes"
        with patch.object(
            tools, "storage_torrent_bytes", AsyncMock(return_value=58)
        ) as union:
            access = await tools.access_mod_action(request=None, mod_id=1)
            with patch.object(access, "sizes", SimpleNamespace(value=False)):
                await self.call("GET", route, status=403)
                await self.call("GET", route + "?editor=true", status=403)
            with patch.object(access, "authenticated", False):
                await self.call("GET", route, status=401)
            union.assert_not_awaited()
            with patch.object(self.edit, "new_version", SimpleNamespace(value=False)):
                response = await self.client.get(route)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["cache-control"], "private, no-store")
            self.assertEqual(
                response.json(),
                dict(
                    builds_count=3, size_direct=150, size_torrent=58, size_unpacked=360
                ),
            )
            self.assertEqual(union.await_args.args[0].count(b"jar/mods/1/"), 3)
            self.assertNotIn(b"jar/mods/2/", union.await_args.args[0])
            self.assertEqual(
                (await self.call("GET", "/mods/2/sizes"))["size_torrent"], 40
            )
            self.assertEqual(
                await self.call("GET", "/mods/3/sizes"),
                dict(builds_count=0, size_direct=0, size_torrent=0, size_unpacked=0),
            )
            union.assert_awaited_once()
            with patch.object(
                tools, "access_admin", side_effect=standarts.ForbiddenError()
            ):
                await self.call(
                    "GET", "/catalog/statistics?include_unpublished=true", status=403
                )
            account_session = AsyncMock()
            account_session.__aenter__.return_value.scalar.return_value = 1
            with (
                patch.object(tools, "access_admin", AsyncMock(return_value=True)),
                patch.object(
                    api_catalog_statistics.account,
                    "AsyncSessionLocal",
                    return_value=account_session,
                ),
            ):
                full = await self.call(
                    "GET", "/catalog/statistics?include_unpublished=true"
                )
                self.assertEqual(
                    (
                        full["mods_count"],
                        full["builds_count"],
                        full["database_size_direct_bytes"],
                    ),
                    (3, 4, 200),
                )
                self.assertEqual(union.await_args.args[0].count(b"jar/mods/"), 4)
                listed = await self.call("GET", "/catalog/statistics")
                self.assertEqual(
                    (
                        listed["mods_count"],
                        listed["builds_count"],
                        listed["database_size_direct_bytes"],
                    ),
                    (2, 2, 100),
                )

    async def test_catalog_index_migration_and_release_order(self):
        async with self.engine.begin() as c:
            await c.run_sync(db.Base.metadata.create_all)
        v1, a = await self.file(1, "v1")
        _, b = await self.file(1, "v2")
        await self.file(1, "earlier", before=v1)

        async def check_card(expected):
            async with self.engine.connect() as c:
                self.assertEqual(await c.run_sync(index_migration.verify), 1)
                self.assertEqual(
                    await c.scalar(select(db.search_builds.c.build_id)), expected
                )

        await check_card(b)
        await self.call("POST", f"/mods/1/builds/{b}/withdraw")
        await check_card(a)
        await self.call("POST", f"/mods/1/builds/{b}/publish", {})
        await check_card(b)
        async with self.engine.connect() as c:
            await c.run_sync(index_migration.rollback)
            with self.assertRaisesRegex(RuntimeError, "catalog_search"):
                await c.run_sync(db._initialize_catalog)
            self.assertEqual(await c.run_sync(index_migration.apply), 1)
            await c.exec_driver_sql("UPDATE mod_search_builds SET size_direct=12345678")
            with self.assertRaisesRegex(RuntimeError, "Invalid catalog index"):
                await c.run_sync(index_migration.verify)
            await c.rollback()
        await check_card(b)

    async def test_public_preview_and_catalog_follow_the_exact_build(self):
        async with self.engine.begin() as c:
            await c.run_sync(db.Base.metadata.create_all)
        version, a = await self.file(1, "primary")
        _, b = await self.file(1, "alternate", version=version)
        await self.file(2, "loader")
        async with self.sessions.begin() as s:
            (await s.get(db.Mod, 3)).condition = 0
        await self.file(3, "library")
        self.enterContext(patch.object(api_mod, "_load_mod_vote_counts", AsyncMock(return_value={})))
        self.enterContext(patch.object(api_mod, "_load_mod_vote_state", AsyncMock(return_value=(None, 0))))
        for bid, kinds in [(a, ("required", "required")), (b, ("conflict", "unstable"))]:
            await self.edit_build(f"/mods/1/builds/{bid}", relations=dict(add=[
                dict(kind=kind, target_mod_id=mid) for mid, kind in zip((2, 3), kinds)
            ]))
        card = await self.call("GET", "/mods/1?include=builds&relation_limit=1")
        files = {f["id"]: f for f in card["builds"]}
        self.assertEqual(len(files[a]["relations"]), 1)
        self.assertEqual(files[a]["relation_counts"]["required"], 2)
        self.assertEqual(files[b]["relation_counts"]["conflicts"], 2)
        self.assertEqual(len((await self.call("GET", f"/mods/1/builds/{a}"))["relations"]), 2)
        for bid, kind in [(a, "required"), (b, "conflicts")]:
            url = f"/mods?relation_build_id={bid}&relation_kind={kind}"
            page = await self.call("GET", url)
            self.assertEqual({row["id"] for row in page["items"]}, {2, 3})
            self.assertEqual((await self.call("GET", url + "&name=Mod%202"))["pagination"]["total"], 1)
        await self.call("GET", f"/mods?relation_build_id={a}", status=400)
        self.hidden = {1}
        await self.call("GET", url, status=404)
        self.hidden.clear()
        async with self.sessions.begin() as s:
            (await s.get(db.Mod, 3)).public = 2
        preview = await self.call("GET", f"/mods/1/builds/{b}?relation_limit=1")
        self.assertEqual(preview["relation_counts"]["conflicts"], 1)
        self.assertEqual((await self.call("GET", url))["pagination"]["total"], 1)
        await self.call("POST", f"/mods/1/builds/{b}/withdraw")
        await self.call("GET", url, status=404)

    async def test_catalog_requires_all_dependencies_on_one_current_file(self):
        async with self.engine.begin() as c:
            await c.run_sync(db.Base.metadata.create_all)
        version, a = await self.file(1, "primary")
        _, b = await self.file(1, "alternate", version=version)
        await self.file(2, "loader")
        async with self.sessions.begin() as s:
            (await s.get(db.Mod, 3)).condition = 0
        await self.file(3, "library")
        self.enterContext(
            patch.object(api_mod, "_load_mod_vote_counts", AsyncMock(return_value={}))
        )
        loader = dict(target_mod_id=2, kind="required")
        library = dict(target_mod_id=3, kind="optional")
        url = "/mods?game_id=1&dependencies=2&dependencies=3"
        for bid, rule in [(a, loader), (b, library)]:
            await self.edit_build(f"/mods/1/builds/{bid}", **{"relations":dict(add=[rule])})
        self.assertEqual((await self.call("GET", url))["pagination"]["total"], 0)
        await self.call(
            "PATCH", f"/mods/1/builds/{a}", {"revision":1,"relations":dict(add=[library])}
        )
        for query in [url, url + "&name=Mod", url.replace("=2&", "=2:required&")]:
            page = await self.call("GET", query)
            self.assertEqual(page["pagination"]["total"], 1)
            self.assertEqual(page["items"][0]["build_id"], a)

    async def test_catalog_conflict_scope_matches_count_page_and_file(self):
        async with self.engine.begin() as c:
            await c.run_sync(db.Base.metadata.create_all)
        version, a = await self.file(1, "primary")
        _, b = await self.file(1, "alternate", version=version)
        v2, x = await self.file(2, "loader")
        _, y = await self.file(2, "loader-alt", version=v2)
        async with self.sessions.begin() as s:
            (await s.get(db.Mod, 3)).condition = 0  # public stub
        self.enterContext(
            patch.object(api_mod, "_load_mod_vote_counts", AsyncMock(return_value={}))
        )
        query = "/mods?game_id=1&excluded_conflicts=2&excluded_conflicts=3"

        async def patch_rules(mid, bid, *rules):
            url = f"/mods/{mid}/builds/{bid}"
            old = (await self.call("GET", url))["relations"]
            await self.edit_build(url, relations=dict(remove=[r["id"] for r in old], add=list(rules)))

        async def check(allowed, *, other_visible=True):
            for suffix in ("", "&name=Mod", "&sort=-size_direct", "&independent=true"):
                with self.subTest(suffix=suffix, allowed=allowed):
                    page = await self.call("GET", query + suffix)
                    expected = ({1} if allowed else set()) | (
                        {2} if other_visible else set()
                    )
                    self.assertEqual(page["pagination"]["total"], len(expected))
                    cards = {card["id"]: card["build_id"] for card in page["items"]}
                    self.assertEqual(set(cards), expected)
                    if allowed:
                        self.assertIn(cards[1], allowed)

        conflict = dict(kind="conflict", target_mod_id=2)
        await patch_rules(1, a, dict(conflict, target_mod_id=3))
        await patch_rules(1, b, conflict)
        await check({a})  # no file on the stub
        page = await self.call("GET", query + "&page_size=1&page=1")
        self.assertEqual(page["pagination"]["total"], 2)
        self.assertEqual(len(page["items"]), 1)
        await patch_rules(1, a, dict(conflict, target_build_id=x))
        await check({a})  # y remains compatible
        reverse = dict(kind="conflict", target_mod_id=1, target_build_id=a)
        await patch_rules(2, y, reverse)
        await check(set())  # different directions together exclude both variants
        await patch_rules(2, y)
        await patch_rules(1, a, dict(conflict, target_build_tag_ids=[1]))
        await check({a})
        for bid in (x, y):
            await self.edit_build(f"/mods/2/builds/{bid}", **{"tag_ids": {"add": [1]}})
        await check(set())
        await patch_rules(1, a, dict(conflict, lower_version_id=v2))
        await check({a})
        await patch_rules(
            1, a, dict(conflict, lower_version_id=v2, lower_inclusive=True)
        )
        await check(set())
        async with self.sessions.begin() as s:
            (await s.get(db.Mod, 2)).public = 2
        await check({a, b}, other_visible=False)

    async def test_catalog_picks_one_build_for_every_filter_and_card_field(self):
        async with self.engine.begin() as c:
            await c.run_sync(db.Base.metadata.create_all)
        version, first = await self.file(1, "fabric")
        _, second = await self.file(1, "forge", version=version)
        _, old = await self.file(1, "legacy", before=version)
        _, target = await self.file(2, "loader")
        async with self.sessions.begin() as session:
            for bid, size in [(first, 10), (second, 20), (old, 30), (target, 15)]:
                build = await session.get(db.ModBuild, bid)
                build.size_direct = size
                build.size_torrent = size - 1
                build.size_unpacked = size + 1
                build.published_at = datetime(2026, 1, 1, 0, 0, size)
            for mid in (1, 2):
                await catalog_search.refresh(session, mid)
        await self.call(
            "PATCH",
            f"/mods/1/builds/{first}",
            {"revision":0,"relations":dict(add=[dict(target_mod_id=2, kind="required")])},
        )
        await self.call(
            "PATCH",
            f"/mods/2/builds/{target}",
            {
                "revision":0,"relations":dict(add=[dict(target_mod_id=1, kind="conflict", target_build_id=second)])
            },
        )
        self.enterContext(
            patch.object(api_mod, "_load_mod_vote_counts", AsyncMock(return_value={}))
        )

        feed = await self.call("GET", "/mods/feed?game=1")
        self.assertEqual(feed["count"], 2)
        self.assertEqual(feed["size_direct"], {"min": 10, "max": 20})

        async def search(filters):
            return await self.call(
                "GET", "/mods?ids=1&sort=-size_direct&include=dates&" + filters
            )

        for filters in [
            "dependencies=2",
            "dependencies=2:required&include=builds",
            "excluded_conflicts=2",
            "size_direct_max=12",
            "size_unpacked_max=11",
        ]:
            with self.subTest(filters=filters):
                page = await search(filters)
                self.assertEqual(page["pagination"]["total"], 1)
                (card,) = page["items"]
                self.assertEqual(
                    (card["version_id"], card["build_id"]), (version, first)
                )
                self.assertEqual(
                    (card["size_direct"], card["size_torrent"], card["size_unpacked"]),
                    (10, 9, 11),
                )
                self.assertEqual(card["file_published_at"], "2026-01-01T00:00:10")
        for filters in [
            "",
            "independent=true",
            "excluded_dependencies=2",
            "size_direct_min=5",
        ]:
            page = await search(filters)
            self.assertEqual(page["pagination"]["total"], 1)
            self.assertEqual(page["items"][0]["build_id"], second)
        for filters in [
            "dependencies=2&size_direct_min=15",
            "independent=true&excluded_conflicts=2",
            "size_direct_min=25",
        ]:
            self.assertEqual((await search(filters))["pagination"]["total"], 0)
        page = await self.call("GET", "/mods?name=Mod&independent=true")
        self.assertEqual(
            {row["id"]: row["build_id"] for row in page["items"]},
            {1: second, 2: target},
        )
        async with self.sessions.begin() as s:
            (await s.get(db.Mod, 2)).public = 2
        self.assertEqual((await search("dependencies=2"))["items"], [])
        self.assertEqual(
            (await search("excluded_conflicts=2"))["items"][0]["build_id"], second
        )
        async with self.sessions.begin() as s:
            (await s.get(db.Mod, 2)).public = 0
        self.assertEqual(
            (await search("dependencies=2"))["items"][0]["build_id"], first
        )
        await self.call("POST", f"/mods/1/builds/{first}/withdraw")
        self.assertEqual((await search("dependencies=2"))["items"], [])

    async def test_card_sizes_and_dates_follow_one_published_build(self):
        async with self.engine.begin() as c:
            await c.run_sync(db.Base.metadata.create_all)
        first, original = await self.file(1, "original")
        _, current = await self.file(1, "current", version=first)
        _, backfill = await self.file(1, "backfill", before=first)
        _, other = await self.file(2, "other")
        _, draft = await self.file(3, "draft", publish=False)
        async with self.sessions.begin() as session:
            for bid, value in [
                (original, 10),
                (current, 30),
                (backfill, 50),
                (other, 20),
                (draft, 80),
            ]:
                build = await session.get(db.ModBuild, bid)
                build.size_direct = value
                build.size_torrent = value - 1
                build.size_unpacked = value + 1
                if bid != draft:
                    build.published_at = datetime(2026, 1, 1, 0, 0, value)
            for mid in (1, 2):
                await catalog_search.refresh(session, mid)
        with (
            patch.object(
                api_mod, "_load_mod_vote_state", AsyncMock(return_value=(None, 0))
            ),
            patch.object(api_mod, "_load_mod_vote_counts", AsyncMock(return_value={})),
        ):
            keys = ("size_direct", "size_torrent", "size_unpacked", "file_published_at")

            def meta(card):
                return tuple(card.get(k) for k in keys)

            card = await self.call("GET", "/mods/1?include=dates&include=builds")
            self.assertEqual(meta(card), (30, 29, 31, "2026-01-01T00:00:30"))
            self.assertEqual(card["builds"][0]["id"], current)
            self.assertEqual(meta(await self.call("GET", "/mods/3")), (None,) * 4)
            for sort in [
                "size_direct",
                "size_torrent",
                "size_unpacked",
                "file_date",
            ]:
                page = await self.call("GET", f"/mods?sort=-{sort}&include=dates")
                self.assertEqual([m["id"] for m in page["items"]], [1, 2])
                self.assertEqual(meta(page["items"][0]), meta(card))
            async with self.sessions.begin() as session:
                other_file = await session.get(db.ModBuild, other)
                other_file.file_replaced_at = datetime(2026, 2, 1)
            page = await self.call("GET", "/mods?sort=-file_date&include=dates")
            self.assertEqual([m["id"] for m in page["items"]], [2, 1])
            replaced = await self.call("GET", "/mods/2?include=dates")
            for item in (replaced, page["items"][0]):
                self.assertEqual(item["file_replaced_at"], "2026-02-01T00:00:00")
                self.assertEqual(item["file_published_at"], "2026-01-01T00:00:20")
            for sizes in [
                "size_direct_min=30&size_direct_max=40",
                "size_torrent_min=29",
                "size_unpacked_min=31",
            ]:
                page = await self.call("GET", "/mods?" + sizes)
                self.assertEqual(page["pagination"]["total"], 1)
                self.assertEqual([m["id"] for m in page["items"]], [1])
            self.assertEqual(
                (await self.call("GET", "/mods/feed"))["size_direct"],
                {"min": 10, "max": 30},
            )
            account_session = AsyncMock()
            account_session.__aenter__.return_value.scalar.return_value = 1
            with (
                patch.object(
                    api_catalog_statistics.account,
                    "AsyncSessionLocal",
                    return_value=account_session,
                ),
                patch.object(
                    tools, "storage_torrent_bytes", AsyncMock(return_value=75)
                ) as union,
            ):
                stats = await api_catalog_statistics.get_catalog_statistics(
                    SimpleNamespace(app=FastAPI()), Response()
                )
            self.assertEqual(stats["mods_count"], 2)
            self.assertEqual(stats["builds_count"], 4)
            self.assertEqual(stats["database_size_direct_bytes"], 110)
            self.assertEqual(stats["database_size_torrent_bytes"], 75)
            self.assertEqual(stats["database_size_unpacked_bytes"], 114)
            self.assertEqual(union.await_args.args[0].count(b"jar/mods/1/"), 3)
            self.assertEqual(union.await_args.args[0].count(b"jar/mods/2/"), 1)
            self.assertNotIn(b"jar/mods/3/", union.await_args.args[0])
            await self.call("POST", f"/mods/1/builds/{current}/withdraw")
            self.assertEqual(
                meta(await self.call("GET", "/mods/1")),
                (10, 9, 11, "2026-01-01T00:00:10"),
            )
            self.assertEqual(
                (await self.call("GET", "/mods/feed"))["size_direct"],
                {"min": 10, "max": 20},
            )

    async def test_unpack_backfill_targets_a_specific_published_file(self):
        async with self.engine.begin() as c:
            await c.run_sync(db.Base.metadata.create_all)
        v, first = await self.file(1, "first")
        _, second = await self.file(1, "second", version=v)
        _, draft = await self.file(1, "draft", version=v, publish=False)
        async with self.sessions.begin() as s:
            build = await s.get(db.ModBuild, second)
            ref = build.file_ref
            build.size_unpacked = None
            (await s.get(db.ModBuild, draft)).size_unpacked = None
        self.assertEqual(await backfill.load_builds(0), [(second, ref)])
        async with self.sessions() as s:
            refs = dict((await s.execute(select(db.ModBuild.id, db.ModBuild.file_ref))).all())
        self.assertEqual(
            await backfill.flush_updates(
                [dict(id=second, file_ref="stale", size_unpacked=999)], dry_run=False
            ),
            0,
        )
        updated = await backfill.flush_updates(
            [
                {"id": bid, "file_ref": refs[bid], "size_unpacked": 333}
                for bid in (first, second, draft)
            ],
            dry_run=False,
        )
        self.assertEqual(updated, 1)
        async with self.sessions() as s:
            self.assertEqual((await s.get(db.ModBuild, first)).size_unpacked, 120)
            self.assertEqual((await s.get(db.ModBuild, second)).size_unpacked, 333)
            self.assertEqual(
                await s.scalar(
                    select(db.search_builds.c.size_unpacked).where(
                        db.search_builds.c.build_id == second
                    )
                ),
                333,
            )
            self.assertIsNone((await s.get(db.ModBuild, draft)).size_unpacked)

    async def test_stub_requirement_survives_pack_publish_without_phantom_file(self):
        async with self.engine.begin() as conn:
            await conn.run_sync(db.Base.metadata.create_all)
        _, addon = await self.file(1, "addon")
        await self.edit_build(
            f"/mods/1/builds/{addon}",
            relations=dict(add=[dict(kind="required", target_mod_id=2)]),
        )
        for resolve in (False, True):
            report = await self.call(
                "POST", "/mods/build/check", dict(game_id=1, build_ids=[addon], resolve=resolve)
            )
            self.assertEqual(report["status"], "ok")
            self.assertEqual(report["build_ids"], [addon])
            self.assertEqual(report["warnings"], [
                dict(code="INSTALL_SEPARATELY", build_id=addon, target_mod_id=2, name="Mod 2")
            ])
        url = "/modpacks/1/mods"
        saved = await self.call(
            "PATCH", url, dict(revision=0, add=[dict(mod_id=1, build_id=addon)])
        )
        self.assertEqual(saved["install_separately"], {"2": "Mod 2"})
        self.assertEqual(len(saved["items"]), 1)
        self.assertEqual(await self.call("GET", url), saved)
        self.hidden = {2}
        self.assertEqual((await self.call("GET", url))["install_separately"], {})
        self.hidden.clear()
        _, dependency = await self.file(2, "downloadable")
        self.assertEqual((await self.call("GET", url))["install_separately"], {})
        report = await self.call("POST", "/mods/build/check", dict(game_id=1, build_ids=[addon]))
        self.assertEqual(report["status"], "invalid")
        result = await self.call(
            "POST", "/mods/build/check", dict(game_id=1, build_ids=[addon], resolve=True)
        )
        self.assertIn(dependency, result["build_ids"])

    async def test_unstable_is_not_a_dependency_or_a_blocker(self):
        async with self.engine.begin() as c:
            await c.run_sync(db.Base.metadata.create_all)
        _, a = await self.file(1, "a")
        _, b = await self.file(2, "b")
        path = f"/mods/1/builds/{a}"
        warning = dict(kind="unstable", target_mod_id=2)
        edited = await self.edit_build(path, **{"relations":dict(add=[warning])})
        self.assertEqual(edited, await self.call("GET", path + "?editor=true"))
        self.assertEqual(edited["relations"][0]["kind"], "unstable")
        self.assertNotIn("severity", edited["relations"][0])
        for kinds in (("conflict", "unstable"), ("required", "optional")):
            await self.call(
                "PATCH",
                path,
                {"revision":1,"relations":dict(add=[dict(warning, kind=kind) for kind in kinds])},
                409,
            )
        await self.call(
            "PATCH",
            path,
            {"revision":1,"relations":dict(add=[dict(warning, kind="conflict", severity="unstable")])},
            422,
        )
        report = await self.call(
            "POST", "/mods/build/check", dict(game_id=1, build_ids=[a, b])
        )
        self.assertEqual(report["status"], "ok")
        self.assertEqual([w["code"] for w in report["warnings"]], ["UNSTABLE"])
        await self.call(
            "PATCH",
            "/modpacks/1/mods",
            dict(revision=0, add=[dict(mod_id=1, build_id=a), dict(mod_id=2, build_id=b)]),
        )
        async with self.sessions() as s:
            q = select(db.Mod.id).where(db.Mod.id == 1)
            self.assertEqual(
                await s.scalar(catalog_search.filter_mods(q, True, {}, {}, {2})), 1
            )
            self.assertIsNone(
                await s.scalar(
                    catalog_search.filter_mods(q, False, {"any": {2}}, {}, set())
                )
            )

    async def test_alternative_groups_are_local_to_each_build(self):
        async with self.engine.begin() as c:
            await c.run_sync(db.Base.metadata.create_all)
        version, a = await self.file(1, "a")
        _, b = await self.file(1, "b", version=version)
        _, lib = await self.file(2, "lib")
        async with self.sessions.begin() as s:
            (await s.get(db.Mod, 3)).public = 2
        _, extra = await self.file(3, "extra")
        links = [
            dict(
                kind="required",
                target_mod_id=mid,
                target_build_id=bid,
                any_of_group_id=7,
            )
            for mid, bid in [(2, lib), (3, extra)]
        ]
        for bid in (a, b):
            path = f"/mods/1/builds/{bid}"
            edited = await self.edit_build(path, **{"relations":dict(add=links)})
            self.assertEqual(edited, await self.call("GET", path + "?editor=true"))
            self.assertNotIn("warnings", edited)
            self.assertEqual(edited["relations"][1]["warning"], "PRIVATE_TARGET")
            self.assertEqual(
                [r["any_of_group_id"] for r in edited["relations"]], [7, 7]
            )
        self.hidden = {3}
        data = await self.call("GET", f"/mods/1/versions/{version}")
        self.assertEqual(len(data["builds"]), 2)
        for build in data["builds"]:
            self.assertEqual(len(build["relations"]), 1)
            self.assertIsNone(build["relations"][0]["any_of_group_id"])

    async def test_startup_rejects_partially_updated_catalog(self):
        async with self.engine.begin() as c:
            await c.run_sync(db._initialize_catalog)
            for table, field in (
                ("mods", "size_direct"),
                ("mod_build_relations", "severity"),
            ):
                await c.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {field} INT")
                with self.assertRaisesRegex(RuntimeError, "offline mod_versions"):
                    await c.run_sync(db._initialize_catalog)
                await c.exec_driver_sql(f"ALTER TABLE {table} DROP COLUMN {field}")
            await c.run_sync(db._initialize_catalog)

    async def test_upgrade_intermediate_build_schema(self):
        from migration_scripts import build_replacement as upgrade

        async with self.engine.connect() as c:
            await c.run_sync(db.Base.metadata.create_all)
            await c.run_sync(migration.restore_uploads)
            await c.run_sync(lambda s: upgrade.allow_jar(s, False))
            await c.exec_driver_sql("""ALTER TABLE mod_builds DROP COLUMN file_replaced_at,
               ADD COLUMN supersedes_id INT NULL,
               ADD FOREIGN KEY (supersedes_id) REFERENCES mod_builds(id) ON DELETE SET NULL""")
            await c.exec_driver_sql("""INSERT INTO mod_versions
                (id,mod_id,game_id,name,request_id,version_order,status)
                VALUES (1,1,1,'v1','v1',1,'published')""")
            await c.exec_driver_sql("""INSERT INTO mod_builds
                (id,version_id,mod_id,game_id,request_id,file_ref,filename,pack_format,status,supersedes_id)
                VALUES (1,1,1,1,'a','mods/1/builds/a','a.jar','jar','published',NULL),
                       (2,1,1,1,'b','mods/1/builds/b','b.jar','jar','published',1)""")
            await c.commit()
            self.assertEqual(await c.run_sync(upgrade.check), 2)
            await c.run_sync(upgrade.apply)
            with self.assertRaises(RuntimeError):
                await c.run_sync(db._initialize_catalog)
            await c.run_sync(upgrade.rollback)
            self.assertEqual((await c.exec_driver_sql(
                "SELECT supersedes_id FROM mod_builds WHERE id=2"
            )).scalar_one(), 1)
            await c.run_sync(upgrade.apply)
            await c.run_sync(upgrade.finalize)
            await c.run_sync(db._initialize_catalog)

    async def test_offline_migration(self):
        async with self.engine.connect() as c:
            await c.run_sync(migration.restore_uploads)
            for sql in (
                "ALTER TABLE mods ADD COLUMN size_direct BIGINT, ADD COLUMN size_torrent BIGINT, "
                "ADD COLUMN size_unpacked BIGINT, ADD COLUMN date_update_file DATETIME, "
                "ADD INDEX ix_mods_feed_bounds (`condition`,public,game,size_direct,size_torrent,size_unpacked)",
                "UPDATE mods SET size_direct=10, size_torrent=9, size_unpacked=20, "
                "date_update_file='2026-03-01 12:34:56' WHERE `condition`=0",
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
            ]:
                with patch.object(
                    migration, "LIMITS", wraps=migration.LIMITS
                ) as limits:
                    limits.build = SimpleNamespace(members_max=512)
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
            self.assertEqual(
                await c.scalar(select(db.ModBuild.filename).where(db.ModBuild.id == 1)),
                "Mod_1.zip",
            )
            with self.assertRaises(RuntimeError):
                await c.run_sync(migration.migrate)
            await c.run_sync(migration.rollback)
            self.assertFalse(await c.run_sync(migration.upload_state))
            self.assertEqual(
                (
                    await c.exec_driver_sql(
                        "SELECT size_direct,size_torrent,size_unpacked,DATE_FORMAT(date_update_file,'%%H:%%i:%%s') "
                        "FROM mods WHERE id=1"
                    )
                ).one(),
                (10, 9, 20, "12:34:56"),
            )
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
                "UPDATE mod_build_relations SET kind='unstable' WHERE kind='conflict'",
                "UPDATE mod_builds SET file_ref='moved' WHERE mod_id=1",
                "UPDATE mod_builds SET size_unpacked=55 WHERE mod_id=1",
                "UPDATE mod_builds SET published_at=NULL WHERE mod_id=1",
            ):
                await c.exec_driver_sql(change)
                with self.assertRaisesRegex(RuntimeError, "Migration mismatch"):
                    await c.run_sync(migration.finalize)
                await c.rollback()

            def interrupt_cleanup(conn):
                execute = conn.exec_driver_sql

                def stop_after_alter(sql, *args, **kwargs):
                    if sql.startswith(f"DROP TABLE {migration.MARKER},"):
                        raise RuntimeError("Simulated interruption")
                    return execute(sql, *args, **kwargs)

                with patch.object(
                    conn, "exec_driver_sql", side_effect=stop_after_alter
                ):
                    migration.finalize(conn)

            with self.assertRaisesRegex(RuntimeError, "Simulated interruption"):
                await c.run_sync(interrupt_cleanup)
            with self.assertRaisesRegex(RuntimeError, "Finalization started"):
                await c.run_sync(migration.rollback)
            with self.assertRaises(RuntimeError):
                await c.run_sync(db._initialize_catalog)
            await c.run_sync(migration.finalize)
            columns = await c.run_sync(lambda s: inspect(s).get_columns("mods"))
            self.assertFalse(
                set(migration.FILE_COLUMNS) & {col["name"] for col in columns}
            )
            self.assertEqual(
                (
                    await c.exec_driver_sql(
                        "SELECT size_direct,size_torrent,size_unpacked,DATE_FORMAT(published_at,'%%H:%%i:%%s') "
                        "FROM mod_builds WHERE id=1"
                    )
                ).one(),
                (10, 9, 20, "12:34:56"),
            )
            await c.run_sync(db._initialize_catalog)
            with self.assertRaises(RuntimeError):
                await c.run_sync(migration.rollback)
