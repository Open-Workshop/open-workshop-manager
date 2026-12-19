from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import Response
from sqlalchemy import create_engine, event, insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from tests.test_mod_query_batches import AsyncSessionAdapter
from open_workshop_manager.api_models import (
    TagCreate,
    TagGroupCreate,
    TagMerge,
    TagPatch,
)
from open_workshop_manager.association import api_association_control
from open_workshop_manager.modpacks import api_modpack
from open_workshop_manager.mods import api_tag, api_tag_group
from open_workshop_manager.sql_logic import sql_catalog as catalog
from open_workshop_manager import standarts, tools


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:")

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(connection, _record):
        connection.execute("PRAGMA foreign_keys=ON")

    tables = [
        catalog.Game.__table__,
        catalog.Mod.__table__,
        catalog.TagGroup.__table__,
        catalog.Tag.__table__,
        catalog.mods_tags,
        catalog.Modpack.__table__,
        catalog.modpacks_tags,
    ]
    catalog.Base.metadata.create_all(engine, tables=tables)
    with Session(engine, expire_on_commit=False) as session:
        session.execute(
            insert(catalog.Game),
            [
                dict(
                    id=i,
                    name=f"Game {i}",
                    type="game",
                    mods_count=0,
                    mods_downloads=0,
                    source="local",
                )
                for i in (1, 2)
            ],
        )
        session.execute(
            insert(catalog.Mod),
            [
                dict(
                    id=10,
                    name="Mod",
                    game=1,
                    size_direct=1, size_torrent=1,
                    rating=0,
                    condition=0,
                    public=0,
                    source="local",
                    downloads=0,
                    adult=False,
                )
            ],
        )
        session.execute(
            insert(catalog.Modpack),
            [
                dict(
                    id=20,
                    name="Pack",
                    game=1,
                    condition=0,
                    public=0,
                    source="local",
                    downloads=0,
                    adult=False,
                    rating=0,
                )
            ],
        )
        session.commit()
        yield session
    engine.dispose()


def test_game_admin_creates_tags_only_for_authorized_game(db):
    request = SimpleNamespace(url="http://test/tags")
    adapter = AsyncSessionAdapter(db)
    seen = []

    async def game_access(*, request, game_id):
        seen.append(game_id)
        return SimpleNamespace(
            edit=SimpleNamespace(tags=SimpleNamespace(value=game_id == 1))
        )

    def require_right(request, access, right):
        if not right.value:
            raise standarts.ForbiddenError(
                detail="Forbidden", instance=str(request.url)
            )

    async def check():
        with (
            patch.object(catalog, "AsyncSessionLocal", return_value=adapter),
            patch.object(tools, "access_game_action", side_effect=game_access),
            patch.object(tools, "require_access_right", side_effect=require_right),
        ):
            group = await api_tag_group.create_tag_group(
                Response(), request, TagGroupCreate(name="Type", game_id=1)
            )
            tag = await api_tag.create_tag(
                Response(),
                request,
                TagCreate(name="Adventure", game_id=1, group_id=group.id),
            )
            assert tag.game_id == 1 and tag.group.game_id == 1
            with pytest.raises(standarts.ForbiddenError):
                await api_tag.create_tag(
                    Response(), request, TagCreate(name="No", game_id=2)
                )
            with pytest.raises(standarts.ConflictError):
                # The caller can manage game 1, but cannot move a game-2 group into it.
                db.add(catalog.TagGroup(id=42, name="Other", game_id=2))
                db.commit()
                await api_tag.create_tag(
                    Response(), request, TagCreate(name="No", game_id=1, group_id=42)
                )

    asyncio.run(check())
    assert seen == [1, 1, 2, 1]


def test_cross_game_tag_and_merge_are_rejected(db):
    request = SimpleNamespace(url="http://test")
    adapter = AsyncSessionAdapter(db)
    db.add_all(
        [
            catalog.Tag(id=1, name="First", game_id=1),
            catalog.Tag(id=2, name="Second", game_id=2),
        ]
    )
    db.commit()

    async def check():
        access = SimpleNamespace(edit=SimpleNamespace(tags=SimpleNamespace(value=True)))
        with (
            patch.object(catalog, "AsyncSessionLocal", return_value=adapter),
            patch.object(tools, "access_game_action", AsyncMock(return_value=access)),
            patch.object(tools, "require_access_right"),
            patch.object(api_association_control.tools, "access_mods", AsyncMock()),
            patch.object(api_modpack.tools, "access_modpacks", AsyncMock()),
        ):
            with pytest.raises(standarts.ConflictError):
                await api_tag.merge_tags(Response(), request, TagMerge(tags=[1, 2]))
            with pytest.raises(standarts.ConflictError):
                await api_association_control.add_mod_tag(request, 10, 2)
            with pytest.raises(standarts.ConflictError):
                await api_modpack.add_modpack_tag(request, 20, 2)
            assert db.execute(select(catalog.mods_tags)).all() == []
            assert db.execute(select(catalog.modpacks_tags)).all() == []
            await api_association_control.add_mod_tag(request, 10, 1)
            await api_modpack.add_modpack_tag(request, 20, 1)
            assert db.execute(select(catalog.mods_tags)).all() == [(10, 1, 1)]
            assert db.execute(select(catalog.modpacks_tags)).all() == [(20, 1, 1)]

    asyncio.run(check())


def test_database_rejects_cross_game_references(db):
    db.add_all(
        [
            catalog.TagGroup(id=42, name="Other", game_id=2),
            catalog.Tag(id=2, name="Other", game_id=2),
        ]
    )
    db.commit()
    with pytest.raises(IntegrityError):
        db.execute(
            insert(catalog.Tag).values(id=3, name="Bad group", game_id=1, group_id=42)
        )
    db.rollback()
    with pytest.raises(IntegrityError):
        db.execute(insert(catalog.mods_tags).values(mod_id=10, tag_id=2, game_id=1))
    db.rollback()
    with pytest.raises(IntegrityError):
        db.execute(
            insert(catalog.modpacks_tags).values(modpack_id=20, tag_id=2, game_id=1)
        )
    db.rollback()


def test_database_rejects_changing_a_tagged_mod_to_another_game(db):
    db.add(catalog.Tag(id=1, name="First", game_id=1))
    db.commit()
    db.execute(insert(catalog.mods_tags).values(mod_id=10, tag_id=1, game_id=1))
    db.execute(insert(catalog.modpacks_tags).values(modpack_id=20, tag_id=1, game_id=1))
    db.commit()
    with pytest.raises(IntegrityError):
        db.execute(update(catalog.Mod).where(catalog.Mod.id == 10).values(game=2))
    db.rollback()
    with pytest.raises(IntegrityError):
        db.execute(
            update(catalog.Modpack).where(catalog.Modpack.id == 20).values(game=2)
        )
    db.rollback()


def test_merge_keeps_one_link_for_each_mod_and_modpack(db):
    db.add_all(
        [
            catalog.Tag(id=1, name="First", game_id=1),
            catalog.Tag(id=2, name="Second", game_id=1),
        ]
    )
    db.commit()
    db.execute(
        insert(catalog.mods_tags),
        [
            {"mod_id": 10, "tag_id": 1, "game_id": 1},
            {"mod_id": 10, "tag_id": 2, "game_id": 1},
        ],
    )
    db.execute(
        insert(catalog.modpacks_tags),
        [
            {"modpack_id": 20, "tag_id": 1, "game_id": 1},
            {"modpack_id": 20, "tag_id": 2, "game_id": 1},
        ],
    )
    db.commit()
    adapter = AsyncSessionAdapter(db)
    request = SimpleNamespace(url="http://test/tags/merge")
    access = SimpleNamespace(edit=SimpleNamespace(tags=SimpleNamespace(value=True)))

    async def check():
        with (
            patch.object(catalog, "AsyncSessionLocal", return_value=adapter),
            patch.object(tools, "access_game_action", AsyncMock(return_value=access)),
            patch.object(tools, "require_access_right"),
        ):
            merged = await api_tag.merge_tags(
                Response(), request, TagMerge(tags=[1, 2])
            )
        assert db.execute(select(catalog.mods_tags)).all() == [(10, merged.id, 1)]
        assert db.execute(select(catalog.modpacks_tags)).all() == [(20, merged.id, 1)]
        assert db.get(catalog.Tag, 1) is None
        assert db.get(catalog.Tag, 2) is None

    asyncio.run(check())


def test_ungrouped_tag_creation_and_group_removal_keep_game(db):
    db.add(catalog.TagGroup(id=42, name="Type", game_id=1))
    db.commit()
    adapter = AsyncSessionAdapter(db)
    request = SimpleNamespace(url="http://test/tags")
    access = SimpleNamespace(edit=SimpleNamespace(tags=SimpleNamespace(value=True)))

    async def check():
        with (
            patch.object(catalog, "AsyncSessionLocal", return_value=adapter),
            patch.object(tools, "access_game_action", AsyncMock(return_value=access)),
            patch.object(tools, "require_access_right"),
        ):
            plain = await api_tag.create_tag(
                Response(), request, TagCreate(name="Plain", game_id=1)
            )
            grouped = await api_tag.create_tag(
                Response(), request, TagCreate(name="Grouped", game_id=1, group_id=42)
            )
            updated = await api_tag.patch_tag(
                request, grouped.id, TagPatch(group_id=None)
            )
        assert plain.game_id == 1 and plain.group is None
        assert updated.game_id == 1 and updated.group is None
        assert db.get(catalog.Tag, grouped.id).game_id == 1

    asyncio.run(check())


def test_game_tag_list_contains_grouped_and_ungrouped(db):
    db.add_all(
        [
            catalog.TagGroup(id=1, name="Type", game_id=1),
            catalog.Tag(id=1, name="Grouped", game_id=1, group_id=1),
            catalog.Tag(id=2, name="Ungrouped", game_id=1),
            catalog.Tag(id=3, name="Other game", game_id=2),
        ]
    )
    db.commit()
    request = SimpleNamespace(url="http://test/tags")
    adapter = AsyncSessionAdapter(db)

    async def check():
        with patch.object(catalog, "AsyncSessionLocal", return_value=adapter):
            all_tags = await api_tag.list_tags(
                request,
                page_size=20,
                page=0,
                name=None,
                ids=[],
                game_id=1,
                ungrouped=False,
                include=["group"],
            )
            ungrouped = await api_tag.list_tags(
                request,
                page_size=20,
                page=0,
                name=None,
                ids=[],
                game_id=1,
                ungrouped=True,
                include=["group"],
            )
        assert [tag.id for tag in all_tags["items"]] == [1, 2]
        assert [tag.id for tag in ungrouped["items"]] == [2]

    asyncio.run(check())
