from __future__ import annotations

import asyncio
import datetime
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI, Response
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, insert, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

# Install the same optional-driver stubs as the route tests before importing the API.
from tests.test_mod_list_size_filter import _mod
from open_workshop_manager import reputation
from open_workshop_manager import main as app_main
from open_workshop_manager.app import api_catalog_statistics
from open_workshop_manager.mods import api_mod
from open_workshop_manager.games import api_game
from open_workshop_manager.social import api_profile
from open_workshop_manager.association import api_association_control, api_association_getter
from open_workshop_manager.uploads import api_uploads
from open_workshop_manager.sql_logic import sql_account as account, sql_catalog as catalog


class AsyncSessionAdapter:
    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def execute(self, statement):
        return self.session.execute(statement)

    async def scalar(self, statement):
        return self.session.scalar(statement)

    async def connection(self):
        return self.session.connection()

    async def get(self, model, key, **kwargs):
        return self.session.get(model, key, **kwargs)

    async def commit(self):
        self.session.commit()

    async def flush(self):
        self.session.flush()

    def add(self, row):
        self.session.add(row)


class ModBatchQueryTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        tables = [
            catalog.Game.__table__,
            catalog.TagGroup.__table__,
            catalog.Tag.__table__,
            catalog.TagTranslation.__table__,
            catalog.mods_tags,
            catalog.ModVersion.__table__,
            catalog.ModBuild.__table__,
            catalog.search_builds,
            catalog.ModFileDeletion.__table__,
            catalog.BuildRelation.__table__,
            catalog.build_tags,
            catalog.relation_tags,
            catalog.modpacks_and_mods,
            catalog.Resource.__table__,
        ]
        catalog.Base.metadata.create_all(self.engine, tables=tables)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("CREATE TABLE mods_and_authors (mod_id INTEGER, user_id INTEGER, owner BOOLEAN)")
            connection.execute(insert(catalog.Game), [dict(id=1, name="Game", type="game", mods_count=2, mods_downloads=0, source="local")])
            connection.execute(insert(catalog.TagGroup), [dict(language="en", id=1, name="Type", game_id=1)])
            connection.execute(insert(catalog.Tag), [dict(language="en", id=1, name="Zulu", group_id=1, game_id=1), dict(language="en", id=2, name="Alpha", group_id=None, game_id=1)])
            connection.execute(insert(catalog.mods_tags), [dict(mod_id=1, tag_id=1, game_id=1), dict(mod_id=1, tag_id=2, game_id=1), dict(mod_id=2, tag_id=1, game_id=1)])
            connection.execute(insert(account.mod_and_author), [dict(mod_id=1, user_id=42, owner=True), dict(mod_id=2, user_id=41, owner=False)])
            connection.execute(insert(catalog.Resource), [dict(id=1, type="image", sort_order=1, url="https://example.org/1", owner_type="mods", owner_id=1), dict(id=2, type="image", sort_order=0, url="https://example.org/2", owner_type="mods", owner_id=1)])
        self.session = Session(self.engine)
        self.adapter = AsyncSessionAdapter(self.session)
        self.rows = [_mod(mod_id=1, game=1), _mod(mod_id=2, game=1), _mod(mod_id=3, game=None)]

    def tearDown(self):
        self.session.close()
        self.engine.dispose()

    def test_profile_counts_follow_publication_visibility_authorship_and_deletion(self):
        for table in (catalog.Mod, catalog.UploadJob, account.Account):
            table.__table__.create(self.engine)
        self.session.add_all([
            account.Account(id=i, username=f"user{i}", registration_date=datetime.datetime.now())
            for i in (41, 42)
        ])
        self.session.add(
            catalog.Mod(
                id=1,
                game=1,
                name="test",
                condition=1,
                public=0,
                source="local",
                downloads=0,
                adult=False,
            )
        )
        self.session.add(
            catalog.ModVersion(id=1, mod_id=1, game_id=1, name="v1", request_id="v1")
        )
        self.session.add(
            catalog.ModBuild(
                id=1,
                mod_id=1,
                version_id=1,
                game_id=1,
                request_id="file",
                job_id="create",
                file_ref="mods/1/builds/create",
                filename="m.zip",
                pack_format="zip",
            )
        )
        self.session.add(
            catalog.UploadJob(
                id="create",
                build_id=1,
                pack_format="zip",
                kind="mod_archive",
                status="created",
                owner_type="mod",
                owner_id=1,
                mode="create",
                transfer_url="test",
                ws_url="test",
            )
        )
        self.session.commit()

        def counts(owner, coauthor):
            self.session.expire_all()
            self.assertEqual(self.session.get(account.Account, 42).author_mods, owner)
            self.assertEqual(self.session.get(account.Account, 41).author_mods, coauthor)

        request = SimpleNamespace(url="http://test/mods/1")
        allowed = SimpleNamespace(value=True)
        access = SimpleNamespace(authenticated=True, owner_id=42, edit=SimpleNamespace(authors=allowed), delete=allowed)
        payload = api_association_control.ModAuthorUpsert(owner=False)
        move = (200, {"direct_bytes": 100, "torrent_bytes": 90, "unpacked_bytes": 125, "content_hash":"digest", "final_path":"archive/mods/1/builds/create"}, True)

        async def upload(mode):
            event = dict(
                mod_id=1, build_id=1, status="success", mode=mode, pack_format="zip"
            )
            response = await api_uploads._handle_archive_completion(request, event, mode)
            self.assertEqual(response.status_code, 200)

        async def exercise():
            await api_association_control.put_mod_author(request, 1, 41, payload)
            counts(0, 0)
            await upload("create")
            counts(0, 0)
            from open_workshop_manager.mods import versions

            with patch.object(versions, "require_edit", AsyncMock()):
                await versions.publish(request, 1, 1, versions.Publish())
            counts(1, 1)
            await upload("create")  # redelivery
            for visibility in (1, 2, 2):
                await api_mod.patch_mod(request, 1, api_mod.ModPatch(public=visibility))
                counts(0, 0)
            await api_association_control.delete_mod_author(request, 1, 41)
            counts(0, 0)
            await api_mod.patch_mod(request, 1, api_mod.ModPatch(public=0))
            counts(1, 0)
            for _ in range(2):
                await api_association_control.put_mod_author(request, 1, 41, payload)
                counts(1, 1)
            await api_association_control.delete_mod_author(request, 1, 41)
            counts(1, 0)
            await api_association_control.put_mod_author(request, 1, 41, payload)
            await api_mod.delete_mod(request, 1)
            counts(0, 0)

        with (
            patch.object(catalog, "AsyncSessionLocal", return_value=self.adapter),
            patch.object(account, "AsyncSessionLocal", return_value=self.adapter),
            patch.object(api_mod.tools, "access_mods", AsyncMock(return_value=True)),
            patch.object(api_mod.tools, "access_mod_action", AsyncMock(return_value=access)),
            patch.object(api_mod.tools, "storage_job_move", AsyncMock(return_value=move)),
            patch.object(api_mod.tools, "delete_resources", AsyncMock(return_value=True)),
            patch.object(api_mod.tools, "storage_file_delete", AsyncMock(return_value=True)),
            patch.object(api_mod.mod_events, "enqueue_mod_event", AsyncMock()),
            patch.object(api_uploads, "_cache_committed_job_status"),
        ):
            asyncio.run(exercise())

    def test_deleting_a_draft_does_not_decrement_game_count(self):
        catalog.UploadJob.__table__.create(self.engine)
        catalog.Mod.__table__.create(self.engine)
        account.Account.__table__.create(self.engine)
        request = SimpleNamespace(url="http://test/mods/1")
        access = SimpleNamespace(authenticated=True, delete=SimpleNamespace(value=True))

        async def delete_one(mod_id):
            with (
                patch.object(catalog, "AsyncSessionLocal", return_value=self.adapter),
                patch.object(api_mod.tools, "access_mod_action", AsyncMock(return_value=access)),
                patch.object(api_mod.tools, "delete_resources", AsyncMock(return_value=True)),
                patch.object(api_mod.tools, "storage_file_delete", AsyncMock(return_value=True)),
                patch.object(api_mod.mod_events, "enqueue_mod_event", AsyncMock()),
            ):
                result = await api_mod.delete_mod(request, mod_id)
                self.assertEqual(result.status_code, 204)

        for mod_id, condition, game, expected in (
            (10, 1, 1, 2),
            (11, 0, 1, 1),
            (12, 0, None, 1),
        ):
            with self.subTest(condition=condition, game=game):
                self.session.execute(
                    insert(catalog.Mod).values(
                        id=mod_id, name="test", rating=0, condition=condition,
                        public=0, source="local", downloads=0, game=game, adult=False,
                    )
                )
                self.session.commit()
                asyncio.run(delete_one(mod_id))
                self.session.expire_all()
                self.assertIsNone(self.session.get(catalog.Mod, mod_id))
                self.assertEqual(self.session.get(catalog.Game, 1).mods_count, expected)

    def test_game_deletion_checks_dependents_before_touching_resources(self):
        catalog.Mod.__table__.create(self.engine)
        catalog.Modpack.__table__.create(self.engine)
        catalog.Genre.__table__.create(self.engine)
        catalog.GenreTranslation.__table__.create(self.engine)
        catalog.game_genres.create(self.engine)
        request = SimpleNamespace(url="http://test/games/1")
        access = SimpleNamespace(delete=SimpleNamespace(value=True))
        cleanup = AsyncMock(return_value=True)

        async def delete_game():
            with (
                patch.object(catalog, "AsyncSessionLocal", return_value=self.adapter),
                patch.object(api_game.tools, "access_game_action", AsyncMock(return_value=access)),
                patch.object(api_game.tools, "require_access_right"),
                patch.object(api_game.tools, "delete_resources", cleanup),
            ):
                return await api_game.delete_game(request, 1)

        # Both published and unfinished mods prevent deletion, including when
        # the caller has the access service's delete right.
        for mod_id, condition in ((10, 0), (11, 1)):
            with self.subTest(condition=condition):
                self.session.execute(insert(catalog.Mod).values(
                    id=mod_id, name="test", rating=0, condition=condition,
                    public=0, source="local", downloads=0, game=1, adult=False,
                ))
                self.session.commit()
                with self.assertRaises(api_game.standarts.ConflictError) as raised:
                    asyncio.run(delete_game())
                self.assertEqual(raised.exception.problem.code, "GAME_NOT_EMPTY")
                cleanup.assert_not_awaited()
                self.assertIsNotNone(self.session.get(catalog.Game, 1))
                self.session.execute(catalog.Mod.__table__.delete().where(catalog.Mod.id == mod_id))
                self.session.commit()

        self.session.execute(insert(catalog.Modpack).values(
            id=20, name="pack", condition=0, public=0, source="local",
            downloads=0, game=1, adult=False, rating=0,
        ))
        self.session.commit()
        with self.assertRaises(api_game.standarts.ConflictError):
            asyncio.run(delete_game())
        cleanup.assert_not_awaited()
        self.session.execute(catalog.Modpack.__table__.delete().where(catalog.Modpack.id == 20))
        self.session.commit()

        response = asyncio.run(delete_game())
        self.assertEqual(response.status_code, 202)
        self.session.expire_all()
        self.assertEqual(self.session.get(catalog.Game, 1).condition, 1)
        cleanup.assert_not_awaited()

    def test_password_change_and_removal_revoke_only_that_users_active_sessions(self):
        account.Account.__table__.create(self.engine)
        account.Session.__table__.create(self.engine)
        self.session.add_all([
            account.Account(id=7, username="owner", registration_date=datetime.datetime.now(), password_hash="old"),
            account.Account(id=8, username="other", registration_date=datetime.datetime.now()),
            account.Session(id=1, owner_id=7, broken=None),
            account.Session(id=2, owner_id=7, broken="logged out"),
            account.Session(id=3, owner_id=8, broken=None),
        ])
        self.session.commit()
        request = SimpleNamespace(url="http://test/profiles/7/password")
        access = SimpleNamespace(
            authenticated=True, owner_id=7,
            edit=SimpleNamespace(password=SimpleNamespace(value=True)),
        )

        async def change():
            with (
                patch.object(account, "AsyncSessionLocal", return_value=self.adapter),
                patch.object(api_profile.tools, "access_profile", AsyncMock(return_value=access)),
            ):
                return await api_profile.patch_profile_password(
                    request, 7, api_profile.ProfilePasswordPatch(new_password="long-enough-password")
                )

        async def remove():
            with (
                patch.object(account, "AsyncSessionLocal", return_value=self.adapter),
                patch.object(api_profile.tools, "access_profile", AsyncMock(return_value=access)),
            ):
                return await api_profile.delete_profile_password(request, 7)

        self.assertEqual(asyncio.run(change()).status_code, 204)
        self.session.expire_all()
        self.assertEqual(self.session.get(account.Session, 1).broken, "password changed")
        self.assertEqual(self.session.get(account.Session, 2).broken, "logged out")
        self.assertIsNone(self.session.get(account.Session, 3).broken)

        self.session.get(account.Session, 1).broken = None
        self.session.commit()
        self.assertEqual(asyncio.run(remove()).status_code, 204)
        self.session.expire_all()
        self.assertEqual(self.session.get(account.Session, 1).broken, "password removed")
        self.assertEqual(self.session.get(account.Session, 2).broken, "logged out")
        self.assertIsNone(self.session.get(account.Session, 3).broken)
        self.assertIsNone(self.session.get(account.Account, 7).password_hash)

        # Adding a first password is account linking, not a password reset.
        self.session.get(account.Session, 1).broken = None
        self.session.commit()
        self.assertEqual(asyncio.run(change()).status_code, 204)
        self.session.expire_all()
        self.assertIsNone(self.session.get(account.Session, 1).broken)

    def test_profile_deletion_works_with_schema_created_from_models(self):
        account.Account.__table__.create(self.engine)
        account.Session.__table__.create(self.engine)
        account.ProfileDeletion.__table__.create(self.engine)
        account.blocked_account_creation.create(self.engine)
        catalog.UploadJob.__table__.create(self.engine)
        self.session.add(account.Account(
            id=7, username="owner", registration_date=datetime.datetime.now(),
            google_id="example-provider", about="about", avatar_url="", grade="member", password_hash="hash",
        ))
        self.session.add(account.Session(id=1, owner_id=7, broken=None))
        self.session.commit()
        request = SimpleNamespace(url="http://test/profiles/7")
        access = SimpleNamespace(authenticated=True, delete=SimpleNamespace(value=True))

        async def delete_profile():
            with (
                patch.object(account, "AsyncSessionLocal", return_value=self.adapter),
                patch.object(api_profile.tools, "access_profile", AsyncMock(return_value=access)),
            ):
                return await api_profile.delete_profile(request, 7)

        response = asyncio.run(delete_profile())
        self.assertEqual(response.status_code, 202)
        self.session.expire_all()
        row = self.session.get(account.Account, 7)
        self.assertEqual(row.google_id, "example-provider")
        self.assertEqual(row.password_hash, "hash")
        self.assertEqual((row.username, row.about, row.avatar_url, row.grade), (None, "", "", ""))
        self.assertEqual(self.session.get(account.Session, 1).broken, "account deleted")
        self.assertIsNotNone(self.session.get(account.ProfileDeletion, 7))
        self.assertEqual(self.session.execute(select(account.blocked_account_creation)).all(), [])

    def test_separate_requirements_respect_visibility_and_build_constraints(self):
        from open_workshop_manager.mods import api_mod_build as service
        from open_workshop_manager.modpacks import api_modpack

        catalog.Mod.__table__.create(self.engine)
        for mid in (1, 2):
            self.session.add(
                catalog.Mod(
                    id=mid, game=1, condition=0, public=0, name="Example",
                    source="local", downloads=0,
                )
            )
            self.session.add(
                catalog.ModVersion(
                    id=mid,
                    mod_id=mid,
                    game_id=1,
                    name="v",
                    request_id="v",
                    status="published",
                    version_order=1,
                )
            )
            self.session.add(
                catalog.ModBuild(
                    id=mid,
                    mod_id=mid,
                    version_id=mid,
                    game_id=1,
                    request_id="b",
                    file_ref=f"mods/{mid}/builds/test",
                    filename="m.zip",
                    pack_format="zip",
                    status="published",
                )
            )
        for mid in (3, 4):
            self.session.add(catalog.Mod(
                id=mid, game=1, condition=0, public=0, name=f"DLC {mid}", source="local", downloads=0,
            ))
            self.session.add(catalog.BuildRelation(
                id=mid, build_id=1, game_id=1, mod_id=1, target_mod_id=mid, kind="required",
            ))
        self.session.commit()

        def run(resolve=False):
            with patch.object(service, "visible_targets", AsyncMock(return_value={1, 2, 3})):
                return asyncio.run(service.check(
                    self.adapter, None, service.CheckBuilds(game_id=1, build_ids=[1], resolve=resolve),
                    authorized_mods={1},
                ))

        for report in (run(), run(True)):
            self.assertEqual(report["status"], "ok")
            self.assertEqual(report["build_ids"], [1])
            self.assertEqual(report["warnings"], [
                dict(code="INSTALL_SEPARATELY", build_id=1, target_mod_id=3, name="DLC 3")
            ])
        with patch.object(api_modpack, "visible_targets", AsyncMock(return_value={3})):
            self.assertEqual(asyncio.run(api_modpack._separate_mods(self.adapter, None, [1])), {3: "DLC 3"})
        self.session.add(catalog.BuildRelation(
            id=5, build_id=1, game_id=1, mod_id=1, target_mod_id=2, kind="required",
        ))
        self.session.commit()
        self.assertEqual(run()["status"], "invalid")
        self.assertIn(2, run(True)["build_ids"])
        # A specific file cannot be satisfied by an external installation.
        self.session.get(catalog.BuildRelation, 3).target_build_id = 300
        self.session.commit()
        self.assertEqual(run(True)["status"], "invalid")
        self.assertEqual(run()["warnings"], [])

    def test_batch_matches_single_mod_results_for_builds(self):
        catalog.Mod.__table__.create(self.engine)
        for mid in (1, 2):
            self.session.add(
                catalog.Mod(
                    id=mid, game=1, condition=0, public=0, name="Example",
                    source="local", downloads=0,
                )
            )
            self.session.add(
                catalog.ModVersion(
                    id=mid,
                    mod_id=mid,
                    game_id=1,
                    name="v",
                    request_id="v",
                    status="published",
                    version_order=1,
                )
            )
            self.session.add(
                catalog.ModBuild(
                    id=mid,
                    mod_id=mid,
                    version_id=mid,
                    game_id=1,
                    request_id="b",
                    file_ref=f"mods/{mid}/builds/test",
                    filename="m.zip",
                    pack_format="zip",
                    status="published",
                )
            )
        self.session.add(
            catalog.BuildRelation(
                id=1, build_id=1, game_id=1, mod_id=1, target_mod_id=2, kind="optional"
            )
        )
        self.session.flush()
        self.session.execute(api_mod.catalog_search.populate(catalog.search_builds))
        self.session.commit()
        async def check():
            includes = {
                "game",
                "tags",
                "builds",
                "authors",
                "resources",
                "dates",
                "description",
            }
            original = [
                (
                    await api_mod._serialize_mod_with_includes(
                        self.adapter, None, row, includes
                    )
                ).model_dump(mode="json", exclude_none=True)
                for row in self.rows
            ]
            statements = []

            def count(*args):
                statements.append(args[2])

            event.listen(self.engine, "before_cursor_execute", count)
            try:
                data = await api_mod._load_mod_includes_batch(
                    self.adapter, self.rows, includes, None
                )
                actual = [
                    (
                        await api_mod._serialize_mod_with_includes(
                            self.adapter, None, row, includes, preloaded=data[row.id]
                        )
                    ).model_dump(mode="json", exclude_none=True)
                    for row in self.rows
                ]
            finally:
                event.remove(self.engine, "before_cursor_execute", count)
            self.assertEqual(actual, original)
            self.assertEqual(actual[0]["builds"][0]["relations"][0]["target_mod_id"], 2)
            self.assertEqual(
                len(statements), 10
            )  # includes batched file tags, rules and rule tags
        with patch.object(api_mod.tools, "access_mods", AsyncMock(return_value=[2])):
            asyncio.run(check())

    def test_game_batch_matches_single_game_results(self):
        catalog.Genre.__table__.create(self.engine)
        catalog.GenreTranslation.__table__.create(self.engine)
        catalog.game_genres.create(self.engine)
        with self.engine.begin() as connection:
            connection.execute(insert(catalog.Game), [dict(id=2, name="Other", type="game", mods_count=0, mods_downloads=0, source="local")])
            connection.execute(insert(catalog.Genre), [dict(language="en", id=1, name="Action")])
            connection.execute(insert(catalog.game_genres), [dict(game_id=1, genre_id=1)])
            connection.execute(insert(catalog.Tag), [dict(language="en", id=3, name="Zulu", group_id=None, game_id=2)])
            connection.execute(insert(catalog.Resource), [dict(id=3, type="image", sort_order=0, url="https://example.org/game", owner_type="games", owner_id=1)])
        rows = self.session.execute(select(catalog.Game).order_by(catalog.Game.id)).scalars().all()
        async def check():
            includes = {"genres", "tags", "resources", "statistics"}
            original = [(await api_game._serialize_game_with_includes(self.adapter, None, row, includes)).model_dump(mode="json", exclude_none=True) for row in rows]
            statements = []
            def count(*args):
                statements.append(args[2])
            event.listen(self.engine, "before_cursor_execute", count)
            try:
                data = await api_game._load_game_includes_batch(self.adapter, rows, includes)
                actual = [(await api_game._serialize_game_with_includes(self.adapter, None, row, includes, preloaded=data[row.id])).model_dump(mode="json", exclude_none=True) for row in rows]
            finally:
                event.remove(self.engine, "before_cursor_execute", count)
            self.assertEqual(actual, original)
            self.assertEqual(len(statements), 6)  # one label query each for genres, tags and groups
        asyncio.run(check())

    def test_association_maps_batch_filter_and_preserve_access_checks(self):
        catalog.Mod.__table__.create(self.engine)
        catalog.Genre.__table__.create(self.engine)
        catalog.GenreTranslation.__table__.create(self.engine)
        catalog.game_genres.create(self.engine)
        with self.engine.begin() as connection:
            for mod_id in (1, 2):
                connection.exec_driver_sql("INSERT INTO mods (id, name, rating, `condition`, public, source, downloads, adult) VALUES (?, 'x', 0, 0, 0, 'local', 0, 0)", (mod_id,))
            connection.execute(insert(catalog.Genre), [dict(language="en", id=1, name="Action"), dict(language="en", id=2, name="Strategy")])
            connection.execute(insert(catalog.game_genres), [dict(game_id=1, genre_id=1), dict(game_id=1, genre_id=2), dict(game_id=2, genre_id=2)])
        async def check():
            request = SimpleNamespace(url="http://test/")
            with patch.object(catalog, "AsyncSessionLocal", return_value=self.adapter), patch.object(api_association_getter.tools, "access_mods", AsyncMock(return_value=[1, 2])) as access:
                values = await api_association_getter.get_mod_tags_map(request, [1, 2], [1], True)
                self.assertEqual(values, {"items_by_mod_id": {"1": [1], "2": [1]}})
                access.assert_awaited_once()
                tags = await api_association_getter.get_mod_tags_map(request, [1, 2], [2], False)
                self.assertEqual(tags["items_by_mod_id"]["1"], [{"id": 2, "name": "Alpha", "game_id": 1, "language": "en"}])
                self.assertEqual(tags["items_by_mod_id"]["2"], [])
                values = await api_association_getter.get_game_genres_map(request, [1, 2, 3], [2], True)
                self.assertEqual(values, {"items_by_game_id": {"1": [2], "2": [2], "3": []}})
                genres = await api_association_getter.get_game_genres_map(request, [1, 2], [1], False)
                self.assertEqual(genres, {"items_by_game_id": {"1": [{"id": 1, "name": "Action", "language": "en"}], "2": []}})
        asyncio.run(check())

    def test_cleanup_batches_only_expired_unfinished_empty_resources(self):
        catalog.UploadJob.__table__.create(self.engine)
        with self.engine.begin() as connection:
            connection.execute(insert(catalog.Resource), [dict(id=4, type="image", sort_order=0, url="", owner_type="mods", owner_id=1), dict(id=5, type="image", sort_order=0, url="https://example.org/done", owner_type="mods", owner_id=1), dict(id=6, type="image", sort_order=0, url="", owner_type="mods", owner_id=1)])
            common = dict(kind="resource_image", transfer_url="x", ws_url="x", expires_at=datetime.datetime(2020, 1, 1), mode="create")
            connection.execute(insert(catalog.UploadJob), [dict(common, id="a", status="created", resource_id=4), dict(common, id="b", status="failed", resource_id=5), dict(common, id="c", status="completed", resource_id=6), dict(common, id="d", status="created", resource_id=4)])
        async def check():
            with patch.object(catalog, "AsyncSessionLocal", return_value=self.adapter):
                await app_main._cleanup_expired_upload_jobs_once()
        asyncio.run(check())
        self.assertEqual(set(self.session.execute(select(catalog.Resource.id)).scalars()), {1, 2, 4, 5, 6})
        self.assertEqual(set(self.session.execute(select(catalog.UploadJob.id)).scalars()), {"a", "d"})

    def test_stale_draft_with_pending_upload_is_preserved(self):
        catalog.Mod.__table__.create(self.engine)
        catalog.UploadJob.__table__.create(self.engine)
        old = datetime.datetime(2020, 1, 1)
        with self.engine.begin() as connection:
            for mod_id in (1, 2):
                connection.exec_driver_sql("INSERT INTO mods (id, name, rating, `condition`, public, source, downloads, adult, date_creation) VALUES (?, 'x', 0, 1, 0, 'local', 0, 0, ?)", (mod_id, old))
            connection.execute(insert(catalog.UploadJob), [dict(id="pending", kind="mod_archive", status="created", transfer_url="x", ws_url="x", expires_at=old, owner_id=1, mode="create")])
        async def check():
            with patch.object(catalog, "AsyncSessionLocal", return_value=self.adapter), patch.object(account, "AsyncSessionLocal", return_value=self.adapter):
                await app_main._cleanup_stale_mods_once()
        asyncio.run(check())
        self.assertEqual(self.session.execute(select(catalog.Mod.id)).scalars().all(), [1])
        self.assertTrue(self.session.execute(select(catalog.mods_tags).where(catalog.mods_tags.c.mod_id == 1)).first())
        self.assertEqual(
            self.session.execute(select(account.mod_and_author.c.mod_id)).scalars().all(),
            [1],
        )

    def test_stale_draft_cleanup_rolls_back_if_author_cleanup_fails(self):
        catalog.Mod.__table__.create(self.engine)
        catalog.UploadJob.__table__.create(self.engine)
        with self.engine.begin() as connection:
            connection.execute(insert(catalog.Mod).values(
                id=2, name="draft", rating=0, condition=1, public=0,
                source="local", downloads=0, adult=False,
                date_creation=datetime.datetime(2020, 1, 1),
            ))

        def fail_author_delete(_conn, _cursor, statement, _parameters, _context, _executemany):
            if statement.lower().startswith("delete from mods_and_authors"):
                raise RuntimeError("author cleanup failed")

        event.listen(self.engine, "before_cursor_execute", fail_author_delete)
        try:
            async def check():
                with patch.object(catalog, "AsyncSessionLocal", return_value=self.adapter):
                    with self.assertRaisesRegex(RuntimeError, "author cleanup failed"):
                        await app_main._cleanup_stale_mods_once()
            asyncio.run(check())
        finally:
            event.remove(self.engine, "before_cursor_execute", fail_author_delete)
            self.session.rollback()

        self.assertIsNotNone(self.session.get(catalog.Mod, 2))
        self.assertIsNotNone(self.session.execute(
            select(account.mod_and_author).where(account.mod_and_author.c.mod_id == 2)
        ).first())
        self.assertIsNotNone(self.session.execute(
            select(catalog.mods_tags).where(catalog.mods_tags.c.mod_id == 2)
        ).first())

    def test_name_search_pagination_matches_unoptimized_query(self):
        catalog.Mod.__table__.create(self.engine)
        names = ["Mod Alpha", "another mod", "Мод", "mod_foo", "mod%bar", "nothing"]
        with self.engine.begin() as connection:
            connection.execute(insert(catalog.Game).values(
                id=2, name="Another game", type="game", mods_count=0,
                mods_downloads=0, source="local",
            ))
            connection.execute(insert(catalog.Mod), [
                dict(id=index, name=name, rating=0, condition=0, public=0,
                     source="local", downloads=index // 2, game=1 if index <= 3 else 2,
                     adult=index % 2 == 0)
                for index, name in enumerate(names, 1)
            ])

        app = FastAPI()
        app.include_router(api_mod.router)
        with (
            TestClient(app) as client,
            patch.object(catalog, "AsyncSessionLocal", return_value=self.adapter),
            patch.object(api_mod, "_load_mod_vote_counts", AsyncMock(return_value={})),
        ):
            for name in ("mod", "Мод", "%", "_", "missing"):
                for sort in ("downloads", "-downloads"):
                    for adult in (-1, 0, 1):
                        for page in (0, 1, 5):
                            for game_id in (None, 1):
                                with self.subTest(name=name, sort=sort, adult=adult, page=page, game_id=game_id):
                                    where = [catalog.Mod.condition == 0, catalog.Mod.public == 0,
                                             catalog.Mod.name.ilike(f"%{name}%")]
                                    if game_id is not None:
                                        where.append(catalog.Mod.game == game_id)
                                    if adult != -1:
                                        where.append(catalog.Mod.adult == bool(adult))
                                    ordering = ((catalog.Mod.downloads.desc(), catalog.Mod.id.desc())
                                                if sort.startswith("-")
                                                else (catalog.Mod.downloads.asc(), catalog.Mod.id.asc()))
                                    expected = self.session.execute(
                                        select(catalog.Mod.id).where(*where)
                                        .order_by(*ordering)
                                    ).scalars().all()
                                    params = {"name": name, "adult": adult, "sort": sort,
                                              "page": page, "page_size": 2}
                                    if game_id is not None:
                                        params["game_id"] = game_id
                                    response = client.get("/mods", params=params)
                                    self.assertEqual(response.status_code, 200)
                                    body = response.json()
                                    self.assertEqual(body["pagination"]["total"], len(expected))
                                    self.assertEqual([item["id"] for item in body["items"]], expected[page * 2:page * 2 + 2])

    def test_abandoned_jobs_are_retired_only_after_loader_confirms(self):
        catalog.UploadJob.__table__.create(self.engine)
        catalog.ProviderAvatarImport.__table__.create(self.engine)
        old = datetime.datetime(2020, 1, 1)
        future = datetime.datetime(2099, 1, 1)
        common = dict(kind="resource_image", transfer_url="x", ws_url="x", mode="create")
        with self.engine.begin() as connection:
            connection.execute(insert(catalog.UploadJob), [
                dict(common, id="abandoned", status="created", expires_at=old),
                dict(common, id="active", status="created", expires_at=old),
                dict(common, id="unavailable", status="created", expires_at=old),
                dict(common, id="fresh", status="created", expires_at=future),
            ])
        async def retire(job_id):
            if job_id == "unavailable":
                raise OSError("Loader unavailable")
            return job_id == "abandoned"
        async def check():
            with patch.object(catalog, "AsyncSessionLocal", return_value=self.adapter), \
                 patch.object(app_main.tools, "storage_retire_abandoned_job", side_effect=retire):
                await app_main._retire_abandoned_upload_jobs_once()
        with self.assertLogs(app_main.logger, level="ERROR"):
            asyncio.run(check())
        statuses = dict(self.session.execute(select(catalog.UploadJob.id, catalog.UploadJob.status)).all())
        self.assertEqual(statuses, {"abandoned": "failed", "active": "created", "unavailable": "created", "fresh": "created"})

    def _insert_card(self, connection, mid, size, unpacked, *, game=1, public=0, condition=0):
        connection.execute(insert(catalog.Mod).values(
            id=mid, name="mod", condition=condition, public=public, game=game,
            source="local", rating=0, downloads=0, adult=False,
        ))
        connection.execute(insert(catalog.ModVersion).values(
            id=mid, mod_id=mid, game_id=game, name="v", request_id="v",
            status="published" if not condition else "draft",
            version_order=None if condition else 1,
        ))
        connection.execute(insert(catalog.ModBuild).values(
            id=mid, mod_id=mid, game_id=game, version_id=mid, request_id="b",
            status="published" if not condition else "draft",
            size_direct=size, size_unpacked=unpacked, filename="file.zip",
            pack_format="zip", file_ref=f"mods/{mid}/file",
        ))

        connection.execute(api_mod.catalog_search.populate(catalog.search_builds, mid))

    def test_catalog_statistics_does_not_report_partial_totals(self):
        catalog.Mod.__table__.create(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("CREATE TABLE accounts (id INTEGER PRIMARY KEY)")
            connection.exec_driver_sql("INSERT INTO accounts (id) VALUES (1), (2)")
            for mod_id, condition, size, unpacked in [(1, 0, 12, None), (2, 0, 30, 50), (3, 1, 100, 200)]:
                self._insert_card(connection, mod_id, size, unpacked, condition=condition)
            self._insert_card(connection, 4, 33, 99, public=2)
            self._insert_card(connection, 5, 33, 99, public=1)
        with (
            patch.object(catalog, "AsyncSessionLocal", return_value=self.adapter),
            patch.object(account, "AsyncSessionLocal", return_value=self.adapter),
            patch.object(api_catalog_statistics.tools, "storage_torrent_bytes", AsyncMock(return_value=None)) as union,
        ):
            actual = asyncio.run(api_catalog_statistics.get_catalog_statistics(SimpleNamespace(app=FastAPI()), Response()))
        union.assert_awaited_once_with(b'["archive/mods/1/file","archive/mods/2/file"]')
        self.assertEqual(actual, {
            "mods_count": 2, "builds_count": 2, "users_count": 2, "database_size_direct_bytes": 42,
            "database_size_torrent_bytes": None, "database_size_unpacked_bytes": None, "resources_size_bytes": 0,
        })

    def test_static_association_routes_are_not_shadowed_by_id_routes(self):
        catalog.Genre.__table__.create(self.engine)
        catalog.GenreTranslation.__table__.create(self.engine)
        catalog.game_genres.create(self.engine)
        with self.engine.begin() as connection:
            connection.execute(insert(catalog.Genre), [dict(language="en", id=1, name="Action")])
            connection.execute(insert(catalog.game_genres), [dict(game_id=1, genre_id=1)])
        with patch.object(catalog, "AsyncSessionLocal", return_value=self.adapter):
            client = TestClient(app_main.app)
            response = client.get("/games/genres", params={"game_ids": 1, "only_ids": "true"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"items_by_game_id": {"1": [1]}})

    def test_profile_content_votes_handle_duplicate_authorship_and_both_content_types(self):
        with self.engine.begin() as connection:
            connection.exec_driver_sql("CREATE TABLE modpacks_and_authors (modpack_id INTEGER, user_id INTEGER, owner BOOLEAN)")
            connection.exec_driver_sql("CREATE TABLE reputation_votes (id INTEGER PRIMARY KEY, voter_id INTEGER, target_type TEXT, target_id INTEGER, value INTEGER)")
            connection.execute(insert(account.mod_and_author), [dict(mod_id=1, user_id=42, owner=False), dict(mod_id=1, user_id=42, owner=True)])
            connection.execute(insert(account.modpack_and_author), [dict(modpack_id=7, user_id=42, owner=True)])
            connection.exec_driver_sql("INSERT INTO reputation_votes VALUES (1, 2, 'mod', 1, 1), (2, 3, 'mod', 1, -1), (3, 2, 'modpack', 7, 1), (4, 3, 'modpack', 1, -1), (5, 3, 'profile', 42, -1)")
        async def check():
            return await reputation.load_profile_content_summary(self.adapter, profile_id=42)
        self.assertEqual(asyncio.run(check()), reputation.VoteSummary(rating=67, votes_count=3))

    def test_mod_list_loads_long_text_only_when_requested(self):
        catalog.Mod.__table__.create(self.engine)
        with self.engine.begin() as connection:
            connection.exec_driver_sql("INSERT INTO mods (id,name,short_description,description,rating,`condition`,public,source,downloads,adult) VALUES (1,'one','short','long text',0,0,0,'local',1,0)")
        statements = []
        def capture(_conn, _cursor, statement, _parameters, _context, _executemany):
            if statement.lstrip().upper().startswith("SELECT MODS.ID,"):
                statements.append(statement.lower())
        event.listen(self.engine, "before_cursor_execute", capture)
        try:
            with patch.object(catalog, "AsyncSessionLocal", return_value=self.adapter), patch.object(api_mod, "_load_mod_vote_counts", AsyncMock(return_value={})):
                client = TestClient(app_main.app)
                response = client.get("/mods", params={"page_size": 2})
                self.assertEqual(response.status_code, 200)
                self.assertNotIn("description", response.json()["items"][0])
                self.assertNotIn("mods.description", statements[-1])
                self.session.expire_all()
                response = client.get("/mods", params={"page_size": 2, "include": "description"})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["items"][0]["description"], "long text")
                self.assertIn("mods.description", statements[-1])
        finally:
            event.remove(self.engine, "before_cursor_execute", capture)

    def test_resources_only_urls_loads_no_unneeded_resource_columns(self):
        with self.engine.begin() as connection:
            connection.execute(insert(catalog.Resource), [dict(id=3, type="image", sort_order=0, url="https://example.org/game", owner_type="games", owner_id=1)])
        statements = []
        def capture(_conn, _cursor, statement, _parameters, _context, _executemany):
            if statement.lstrip().upper().startswith("SELECT RESOURCES.ID,"):
                statements.append(statement.lower())
        event.listen(self.engine, "before_cursor_execute", capture)
        try:
            with patch.object(catalog, "AsyncSessionLocal", return_value=self.adapter):
                response = TestClient(app_main.app).get("/resources", params={"owner_type": "games", "owner_id": 1, "only_urls": "true"})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["items"], ["https://example.org/game"])
            self.assertNotIn("resources.size", statements[-1])
            self.assertNotIn("resources.type", statements[-1])
        finally:
            event.remove(self.engine, "before_cursor_execute", capture)

    def test_resources_with_duplicate_owner_preserve_access_check(self):
        client = TestClient(app_main.app)
        params = {"owner_type": "mods", "owner_id": 1, "only_urls": "true"}
        with patch.object(catalog, "AsyncSessionLocal", return_value=self.adapter):
            with patch.object(api_mod.tools, "access_mods", AsyncMock(return_value=[])) as access:
                response = client.get("/resources", params=params)
                self.assertEqual(response.status_code, 403)
                self.assertEqual(access.await_args.kwargs["mods_ids"], [1])
            with patch.object(api_mod.tools, "access_mods", AsyncMock(return_value=[1])):
                response = client.get("/resources", params=params)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["items"], ["https://example.org/2", "https://example.org/1"])

    def test_feed_uses_visible_builds_and_handles_empty_results(self):
        catalog.Mod.__table__.create(self.engine)
        with self.engine.begin() as connection:
            self._insert_card(connection, 10, 12, None)
            self._insert_card(connection, 11, 30, 50)
            self._insert_card(connection, 12, 1, 2, public=2)
            self._insert_card(connection, 13, 100, 200, game=2)
        with patch.object(catalog, "AsyncSessionLocal", return_value=self.adapter):
            client = TestClient(app_main.app)
            for game, expected in [(1, (2, 12, 30, 50, 50)), (999, (0, None, None, None, None))]:
                response = client.get("/mods/feed", params={"game": game})
                self.assertEqual(response.status_code, 200, response.text)
                data = response.json()
                direct, unpacked = data["size_direct"], data["size_unpacked"]
                self.assertEqual((data["count"], direct.get("min"), direct.get("max"),
                                  unpacked.get("min"), unpacked.get("max")), expected)
