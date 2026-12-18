from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import Response
from sqlalchemy import create_engine, insert, select
from sqlalchemy.orm import Session

from tests.test_mod_query_batches import AsyncSessionAdapter
from open_workshop_manager.api_models import TagCreate, TagGroupCreate, TagMerge
from open_workshop_manager.association import api_association_control
from open_workshop_manager.modpacks import api_modpack
from open_workshop_manager.mods import api_tag, api_tag_group
from open_workshop_manager.sql_logic import sql_catalog as catalog
from open_workshop_manager import standarts


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:")
    tables = [
        catalog.Game.__table__,
        catalog.Mod.__table__,
        catalog.TagGroup.__table__,
        catalog.Tag.__table__,
        catalog.allowed_mods_tags,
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
                    size=1,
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
            patch.object(api_tag.tools, "access_game_action", side_effect=game_access),
            patch.object(
                api_tag.tools, "require_access_right", side_effect=require_right
            ),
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
            assert db.execute(select(catalog.allowed_mods_tags)).all() == [(1, tag.id)]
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
            patch.object(
                api_tag.tools, "access_game_action", AsyncMock(return_value=access)
            ),
            patch.object(api_tag.tools, "require_access_right"),
            patch.object(api_association_control.tools, "access_mods", AsyncMock()),
            patch.object(api_modpack.tools, "access_modpacks", AsyncMock()),
        ):
            with pytest.raises(standarts.ConflictError):
                await api_tag.merge_tags(Response(), request, TagMerge(tags=[1, 2]))
            with pytest.raises(standarts.ConflictError):
                await api_association_control.add_mod_tag(request, 10, 2)
            with pytest.raises(standarts.ConflictError):
                await api_modpack.add_modpack_tag(request, 20, 2)
            with pytest.raises(standarts.ConflictError):
                await api_association_control.add_game_tag(request, 1, 2)
            assert db.execute(select(catalog.mods_tags)).all() == []
            assert db.execute(select(catalog.modpacks_tags)).all() == []
            await api_association_control.add_mod_tag(request, 10, 1)
            await api_modpack.add_modpack_tag(request, 20, 1)
            assert db.execute(select(catalog.mods_tags)).all() == [(10, 1)]
            assert db.execute(select(catalog.modpacks_tags)).all() == [(20, 1)]

    asyncio.run(check())
