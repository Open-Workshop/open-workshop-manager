"""Association lookup routes."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import func, select
from sqlalchemy.orm import joinedload

from open_workshop_manager import standarts, tools
from open_workshop_manager.api_helpers import make_list_response, unique_ints
from open_workshop_manager.api_models import GenreListResponse, TagListResponse
from open_workshop_manager.limits import LIMITS
from open_workshop_manager.mods.tag_names import name_filter, tag_language
from open_workshop_manager.mods.tag_serialization import serialize_genre, serialize_tag
from open_workshop_manager.sql_logic import sql_catalog as catalog

router = APIRouter()


def _raise_game_not_found(request: Request) -> None:
    raise standarts.StandardAPIError(
        status_code=404,
        title="Not Found",
        detail="Game not found.",
        code="GAME_NOT_FOUND",
        instance=str(request.url),
    )


def _raise_mod_not_found(request: Request) -> None:
    raise standarts.StandardAPIError(
        status_code=404,
        title="Not Found",
        detail="Mod not found.",
        code="MOD_NOT_FOUND",
        instance=str(request.url),
    )


def _serialize_genres(rows) -> list[dict[str, object]]:
    return [serialize_genre(row).model_dump(mode="json", exclude_none=True) for row in rows]


def _serialize_tags(rows) -> list[dict[str, object]]:
    return [serialize_tag(row).model_dump(mode="json", exclude_none=True) for row in rows]


@router.get(
    "/games/{game_id}/genres",
    tags=["Game", "Genre", "Association"],
    dependencies=[Depends(tag_language)],
    summary="List game genres",
    description="Returns all genres associated with a game.",
    status_code=200,
    response_model=GenreListResponse,
    response_model_exclude_none=True,
    response_description="Paginated genre list.",
)
async def get_game_genres(request: Request, game_id: int) -> dict[str, object]:
    async with catalog.AsyncSessionLocal() as session:
        game = await session.get(catalog.Game, game_id)
        if game is None:
            _raise_game_not_found(request)

        rows = (
            await session.execute(
                select(catalog.Genre)
                .join(catalog.game_genres)
                .where(catalog.game_genres.c.game_id == game_id)
                .order_by(catalog.Genre.name)
            )
        ).scalars().all()

    items = _serialize_genres(rows)
    return make_list_response(items, page=0, page_size=max(len(items), 1), total=len(items))


@router.get(
    "/games/{game_id}/tags",
    dependencies=[Depends(tag_language)],
    tags=["Game", "Tag", "Association"],
    summary="List game tags",
    description=(
        "Returns a paginated list of tags allowed for a game, including grouped tags. "
        "Use name and ID filters to search within the game tag set."
    ),
    status_code=200,
    response_model=TagListResponse,
    response_model_exclude_none=True,
    response_description="Paginated tag list.",
)
async def get_game_tags(
    request: Request,
    game_id: int,
    page_size: int = Query(
        LIMITS.page.default,
        ge=LIMITS.page.min,
        le=LIMITS.page.max,
        description="Maximum number of tags to return per page.",
    ),
    page: int = Query(0, ge=0, description="Zero-based page index."),
    name: str | None = Query(
        default=None,
        max_length=LIMITS.tag.name_max,
        description="Case-insensitive substring filter for the tag name.",
    ),
    ids: list[int] = Query(default_factory=list, description="Limit results to these tag IDs."),
) -> dict[str, object]:
    ids = unique_ints(ids)
    async with catalog.AsyncSessionLocal() as session:
        game = await session.get(catalog.Game, game_id)
        if game is None:
            _raise_game_not_found(request)

        count_stmt = (
            select(func.count())
            .select_from(catalog.Tag)
            .where(catalog.Tag.game_id == game_id)
        )
        list_stmt = (
            select(catalog.Tag)
            .where(catalog.Tag.game_id == game_id)
            .options(joinedload(catalog.Tag.group))
        )

        if name:
            condition = name_filter(catalog.Tag, name)
            count_stmt = count_stmt.where(condition)
            list_stmt = list_stmt.where(condition)

        if ids:
            count_stmt = count_stmt.where(catalog.Tag.id.in_(ids))
            list_stmt = list_stmt.where(catalog.Tag.id.in_(ids))

        total = int((await session.scalar(count_stmt)) or 0)
        offset = page * page_size
        rows = (
            await session.execute(
                list_stmt.order_by(catalog.Tag.group_id, catalog.Tag.name, catalog.Tag.id)
                .offset(offset)
                .limit(page_size)
            )
        ).scalars().all()

    items = _serialize_tags(rows)
    return make_list_response(items, page=page, page_size=page_size, total=total)


@router.get(
    "/mods/tags",
    dependencies=[Depends(tag_language)],
    tags=["Mod", "Tag", "Association"],
    summary="Map mod tags",
    description="Returns tags grouped by mod ID, optionally filtered to specific tags.",
    status_code=200,
)
async def get_mod_tags_map(
    request: Request,
    mod_ids: list[int] = Query(default_factory=list, description="Mod IDs to map."),
    tag_ids: list[int] = Query(default_factory=list, description="Optional tag IDs to filter by."),
    only_ids: bool = Query(default=False, description="Return only tag IDs instead of full tag objects."),
) -> dict[str, object]:
    mod_ids = unique_ints(mod_ids)
    tag_ids = unique_ints(tag_ids)

    if not mod_ids:
        return {"items_by_mod_id": {}}

    if len(mod_ids) + len(tag_ids) > LIMITS.association.filters_max:
        raise standarts.PayloadTooLargeError(
            detail="the maximum complexity of filters is 80 elements in sum",
            instance=str(request.url),
            context={"field": "mod_ids"},
        )

    async with catalog.AsyncSessionLocal() as session:
        rows = (
            await session.execute(
                select(catalog.Mod.id).where(catalog.Mod.id.in_(mod_ids))
            )
        ).scalars().all()
        if rows:
            allowed_ids = await tools.access_mods(request=request, mods_ids=mod_ids, check_mode=True)
            if len(allowed_ids) != len(mod_ids):
                raise standarts.ForbiddenError(
                    detail="Access denied.",
                    instance=str(request.url),
                )

        result: dict[str, list[object]] = {str(mod_id): [] for mod_id in mod_ids}
        if only_ids:
            query = select(catalog.mods_tags.c.mod_id, catalog.Tag.id)
        else:
            query = select(catalog.mods_tags.c.mod_id, catalog.Tag).options(joinedload(catalog.Tag.group))
        query = query.join(catalog.Tag, catalog.Tag.id == catalog.mods_tags.c.tag_id).where(
            catalog.mods_tags.c.mod_id.in_(mod_ids)
        )
        if tag_ids:
            query = query.where(catalog.Tag.id.in_(tag_ids))
        for mod_id, tag in (await session.execute(query)).all():
            item = int(tag) if only_ids else serialize_tag(tag).model_dump(mode="json", exclude_none=True)
            result[str(mod_id)].append(item)

    return {"items_by_mod_id": result}


@router.get(
    "/games/genres",
    tags=["Game", "Genre", "Association"],
    dependencies=[Depends(tag_language)],
    summary="Map game genres",
    description="Returns genres grouped by game ID, optionally filtered to specific genres.",
    status_code=200,
)
async def get_game_genres_map(
    request: Request,
    game_ids: list[int] = Query(default_factory=list, description="Game IDs to map."),
    genre_ids: list[int] = Query(default_factory=list, description="Optional genre IDs to filter by."),
    only_ids: bool = Query(default=False, description="Return only genre IDs instead of full genre objects."),
) -> dict[str, object]:
    game_ids = unique_ints(game_ids)
    genre_ids = unique_ints(genre_ids)

    if not game_ids:
        return {"items_by_game_id": {}}

    if len(game_ids) + len(genre_ids) > LIMITS.association.filters_max:
        raise standarts.PayloadTooLargeError(
            detail="the maximum complexity of filters is 80 elements in sum",
            instance=str(request.url),
            context={"field": "game_ids"},
        )

    async with catalog.AsyncSessionLocal() as session:
        result: dict[str, list[object]] = {str(game_id): [] for game_id in game_ids}
        query = select(
            catalog.game_genres.c.game_id,
            catalog.Genre.id if only_ids else catalog.Genre,
        ).join(catalog.Genre, catalog.Genre.id == catalog.game_genres.c.genre_id).where(
            catalog.game_genres.c.game_id.in_(game_ids)
        )
        if genre_ids:
            query = query.where(catalog.Genre.id.in_(genre_ids))
        for game_id, genre in (await session.execute(query)).all():
            item = int(genre) if only_ids else serialize_genre(genre).model_dump(mode="json", exclude_none=True)
            result[str(game_id)].append(item)

    return {"items_by_game_id": result}
