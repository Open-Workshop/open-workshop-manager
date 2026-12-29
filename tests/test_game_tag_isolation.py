from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import ValidationError
from fastapi import Response
from sqlalchemy import create_engine, event, insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from tests.test_mod_query_batches import AsyncSessionAdapter
from open_workshop_manager.api_models import (
    TagCreate,
    TagGroupCreate,
    TagGroupPatch,
    TagMerge,
    TagPatch,
)
from open_workshop_manager.association import api_association_control
from open_workshop_manager.modpacks import api_modpack
from open_workshop_manager.mods import api_tag, api_tag_group
from open_workshop_manager.mods.tag_names import requested_language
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
        catalog.TagTranslation.__table__,
        catalog.mods_tags,
        catalog.build_tags,
        catalog.relation_tags,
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
                Response(), request, TagGroupCreate(language="en", name="Type", game_id=1)
            )
            tag = await api_tag.create_tag(
                Response(),
                request,
                TagCreate(language="en", name="Adventure", game_id=1, group_id=group.id),
            )
            assert tag.game_id == 1 and tag.group.game_id == 1
            with pytest.raises(standarts.ForbiddenError):
                await api_tag.create_tag(
                    Response(), request, TagCreate(language="en", name="No", game_id=2)
                )
            with pytest.raises(standarts.ConflictError):
                # The caller can manage game 1, but cannot move a game-2 group into it.
                db.add(catalog.TagGroup(language="en", id=42, name="Other", game_id=2))
                db.commit()
                await api_tag.create_tag(
                    Response(), request, TagCreate(language="en", name="No", game_id=1, group_id=42)
                )

    asyncio.run(check())
    assert seen == [1, 1, 2, 1]


def test_cross_game_tag_and_merge_are_rejected(db):
    request = SimpleNamespace(url="http://test")
    adapter = AsyncSessionAdapter(db)
    db.add_all(
        [
            catalog.Tag(language="en", id=1, name="First", game_id=1),
            catalog.Tag(language="en", id=2, name="Second", game_id=2),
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
                await api_tag.merge_tags(Response(), request, TagMerge(language="en", tags=[1, 2]))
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
            catalog.TagGroup(language="en", id=42, name="Other", game_id=2),
            catalog.Tag(language="en", id=2, name="Other", game_id=2),
        ]
    )
    db.commit()
    with pytest.raises(IntegrityError):
        db.execute(
            insert(catalog.Tag).values(language="en", id=3, name="Bad group", game_id=1, group_id=42)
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
    db.add(catalog.Tag(language="en", id=1, name="First", game_id=1))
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
            catalog.Tag(language="en", id=1, name="First", game_id=1),
            catalog.Tag(language="en", id=2, name="Second", game_id=1),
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
                Response(), request, TagMerge(language="en", tags=[1, 2])
            )
        assert db.execute(select(catalog.mods_tags)).all() == [(10, merged.id, 1)]
        assert db.execute(select(catalog.modpacks_tags)).all() == [(20, merged.id, 1)]
        assert db.get(catalog.Tag, 1) is None
        assert db.get(catalog.Tag, 2) is None

    asyncio.run(check())


def test_ungrouped_tag_creation_and_group_removal_keep_game(db):
    db.add(catalog.TagGroup(language="en", id=42, name="Type", game_id=1))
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
                Response(), request, TagCreate(language="en", name="Plain", game_id=1)
            )
            grouped = await api_tag.create_tag(
                Response(), request, TagCreate(language="en", name="Grouped", game_id=1, group_id=42)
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
            catalog.TagGroup(language="en", id=1, name="Type", game_id=1),
            catalog.Tag(language="en", id=1, name="Grouped", game_id=1, group_id=1),
            catalog.Tag(language="en", id=2, name="Ungrouped", game_id=1),
            catalog.Tag(language="en", id=3, name="Other game", game_id=2),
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


def test_create_requires_explicit_language():
    for model in (TagCreate, TagGroupCreate):
        for extra in ({}, {"language": None}, {"language": ""}, {"language": "und"}):
            with pytest.raises(ValidationError):
                model(game_id=1, name="Test", **extra)
    with pytest.raises(ValidationError):
        TagMerge(tags=[1, 2])
    with pytest.raises(ValidationError):
        TagPatch(language=None)


@pytest.fixture
def tag_admin(db):
    with (
        patch.object(
            catalog, "AsyncSessionLocal", return_value=AsyncSessionAdapter(db)
        ),
        patch.object(api_tag, "require_game_tag_access", AsyncMock()),
        patch.object(api_tag_group, "require_game_tag_access", AsyncMock()),
    ):
        yield SimpleNamespace(url="http://test/tags")


@pytest.mark.asyncio
async def test_tag_group_and_tag_translations_follow_language_and_search(db, tag_admin):
    request = tag_admin
    group = await api_tag_group.create_tag_group(
        Response(),
        request,
        TagGroupCreate(
            name="Version",
            language="en",
            game_id=1,
            translations={"ru": "Версия", "zh": "版本"},
        ),
    )
    tag = await api_tag.create_tag(
        Response(),
        request,
        TagCreate(
            name="Weapon",
            language="en",
            game_id=1,
            group_id=group.id,
            translations={"ru": "Оружие", "zh": "武器"},
        ),
    )
    db.expunge_all()
    token = requested_language.set("ru")
    try:
        for query in ("weaPON", "оружие", "武"):
            found = await api_tag.list_tags(
                request,
                page_size=20,
                page=0,
                name=query,
                ids=[],
                game_id=1,
                ungrouped=False,
                include=["group"],
            )
            assert len(found["items"]) == 1
            item = found["items"][0]
            assert (item.id, item.name, item.original_name) == (
                tag.id,
                "Оружие",
                "Weapon",
            )
            assert (item.group.id, item.group.name) == (group.id, "Версия")
        groups = await api_tag_group.list_tag_groups(
            request, page_size=5, page=0, name="版本", game_id=1
        )
        assert [item["name"] for item in groups["items"]] == ["Версия"]
    finally:
        requested_language.reset(token)

    moved = await api_tag.patch_tag(request, tag.id, TagPatch(group_id=None))
    assert moved.name == "Weapon" and moved.translations == {
        "ru": "Оружие",
        "zh": "武器",
    }
    updated = await api_tag.patch_tag(
        request, tag.id, TagPatch(translations={"ru": None})
    )
    assert updated.translations == {"zh": "武器"}
    changed = await api_tag_group.patch_tag_group(
        request, group.id, TagGroupPatch(translations={"zh": "游戏版本"})
    )
    assert changed.translations == {"ru": "Версия", "zh": "游戏版本"}
    await api_tag_group.delete_tag_group(request, group.id)
    await api_tag.delete_tag(request, tag.id)
    assert db.scalars(select(catalog.TagTranslation)).all() == []


@pytest.mark.asyncio
async def test_unique_names_are_checked_on_write_across_kinds_and_all_languages(
    db, tag_admin
):
    async def create(language, name, game=1):
        return await api_tag.create_tag(
            Response(), tag_admin, TagCreate(name=name, language=language, game_id=game)
        )

    first = await create("en", "Straße Café")
    second = await create("ru", "STRASSE   Café")
    await create("en", "Straße Café", game=2)
    assert first.id != second.id
    for language in ("all", "en"):
        with pytest.raises(standarts.ConflictError) as error:
            await api_tag_group.create_tag_group(
                Response(),
                tag_admin,
                TagGroupCreate(
                    game_id=1, language=language, name="  STRASSE  Cafe\u0301  "
                ),
            )
        assert error.value.problem.code == "TAG_NAME_CONFLICT"
        assert error.value.problem.context["tag_id"] in (first.id, second.id)
        db.rollback()

    common = await create("all", "1.6")
    assert (
        len(
            db.scalars(
                select(catalog.TagTranslation).where(
                    catalog.TagTranslation.tag_id == common.id
                )
            ).all()
        )
        == 1
    )
    for language in ("ru", "en", "zh", "all"):
        with pytest.raises(standarts.ConflictError):
            await create(language, "1.6")
        db.rollback()
    with pytest.raises(standarts.ConflictError):
        await api_tag.patch_tag(
            tag_admin, first.id, TagPatch(translations={"zh": "1.6"})
        )
    db.rollback()
    found = await api_tag.list_tags(
        tag_admin,
        page_size=20,
        page=0,
        name="STRASSE",
        ids=[],
        game_id=1,
        ungrouped=False,
        include=[],
    )
    assert {item.id for item in found["items"]} == {first.id, second.id}


@pytest.mark.asyncio
async def test_reclassify_and_merge_keep_manual_translations(db, tag_admin):
    first = await api_tag.create_tag(
        Response(), tag_admin, TagCreate(name="Weapon", language="all", game_id=1)
    )
    second = await api_tag.create_tag(
        Response(), tag_admin, TagCreate(name="武器", language="zh", game_id=1)
    )
    await api_tag.patch_tag(
        tag_admin, first.id, TagPatch(language="en", translations={"ru": "Оружие"})
    )
    merged = await api_tag.merge_tags(
        Response(), tag_admin, TagMerge(language="en", tags=[first.id, second.id])
    )
    assert merged.translations == {"ru": "Оружие", "zh": "武器"}
    assert merged.language == "en"
    assert len(db.scalars(select(catalog.TagTranslation)).all()) == 3
    shared = await api_tag.patch_tag(tag_admin, merged.id, TagPatch(language="all"))
    assert not shared.translations and shared.name == "Weapon"
    assert len(db.scalars(select(catalog.TagTranslation)).all()) == 1
