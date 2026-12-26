"""Shared tag serialization helpers."""

from __future__ import annotations

from sqlalchemy import inspect
from sqlalchemy.exc import NoInspectionAvailable

from open_workshop_manager.mods.tag_names import read_names
from open_workshop_manager.api_models import GenreRead, TagGroupRead, TagRead
from open_workshop_manager.sql_logic import sql_catalog as catalog


def serialize_genre(genre: catalog.Genre) -> GenreRead:
    return GenreRead(id=int(genre.id), **read_names(genre))


def serialize_tag_group(group: catalog.TagGroup) -> TagGroupRead:
    return TagGroupRead(id=int(group.id), game_id=int(group.game_id), **read_names(group))


def serialize_tag(tag: catalog.Tag) -> TagRead:
    group = _loaded_group(tag)
    return TagRead(
        id=int(tag.id),
        **read_names(tag),
        game_id=int(tag.game_id),
        group=serialize_tag_group(group) if group is not None else None,
    )


def _loaded_group(tag: catalog.Tag) -> catalog.TagGroup | None:
    try:
        state = inspect(tag)
    except NoInspectionAvailable:
        return getattr(tag, "group", None)

    if "group" in state.unloaded:
        return None
    return getattr(tag, "group", None)
