"""Modpack REST routes."""

from __future__ import annotations

import datetime
import re
from typing import Literal, NoReturn, Sequence

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy import and_, bindparam, delete, func, insert, select, update
from sqlalchemy.orm import joinedload

from open_workshop_manager import reputation, standarts, tools
from open_workshop_manager.api_helpers import (
    ensure_fields_not_none,
    ensure_non_empty_patch,
    make_list_response,
)
from open_workshop_manager.api_models import (
    GameRead,
    ModAuthorUpsert,
    ModpackCreate,
    ModpackListResponse,
    ModpackModRead,
    ModpackModsRead,
    Composition,
    ModpackModsPatch,
    ModpackModUpsert,
    ModpackPatch,
    ModpackRatingRead,
    ModpackRead,
    RatingVoteUpsert,
    ResourceRead,
    TagListResponse,
    TagRead,
    stringify_source_id,
)
from open_workshop_manager.games.deletion import require_active_game
from open_workshop_manager.limits import LIMITS
from open_workshop_manager.mods.api_mod_build import CHECK_ERRORS, admission, check, separate_requirements
from open_workshop_manager.mods.build_models import CheckBuilds, Id
from open_workshop_manager.mods.tag_names import tag_language
from open_workshop_manager.mods.tag_serialization import serialize_tag
from open_workshop_manager.mods.versions import active, visible_targets
from open_workshop_manager.sql_logic import sql_account as account
from open_workshop_manager.sql_logic import sql_catalog as catalog

router = APIRouter()

ModpackIncludeField = Literal[
    "short_description",
    "description",
    "dates",
    "game",
    "tags",
    "authors",
    "resources",
]

MODPACK_INCLUDE_FIELDS = {
    "short_description",
    "description",
    "dates",
    "game",
    "tags",
    "authors",
    "resources",
}

MODPACK_BAD_REQUEST_RESPONSE = standarts.response_spec(
    standarts.build_problem(
        400,
        title="Bad Request",
        detail="The modpack request contains invalid filters, payload values, or sort fields.",
        code="BAD_REQUEST",
    ),
    "Invalid request parameters.",
)

MODPACK_NOT_FOUND_RESPONSE = standarts.response_spec(
    standarts.build_problem(
        404,
        title="Not Found",
        detail="Modpack not found.",
        code="MODPACK_NOT_FOUND",
    ),
    "Modpack not found.",
)

GAME_NOT_FOUND_RESPONSE = standarts.response_spec(
    standarts.build_problem(
        404,
        title="Not Found",
        detail="Game not found.",
        code="GAME_NOT_FOUND",
    ),
    "Game not found.",
)

MODPACK_CONFLICT_RESPONSE = standarts.response_spec(
    standarts.build_problem(
        409,
        title="Conflict",
        detail="Modpack source already exists.",
        code="MODPACK_SOURCE_ALREADY_EXISTS",
    ),
    "Modpack source already exists.",
)

MODPACK_GAME_MISMATCH_RESPONSE = standarts.response_spec(
    standarts.build_problem(
        409,
        title="Conflict",
        detail="All mods in the modpack must belong to its game.",
        code="MODPACK_MOD_GAME_MISMATCH",
    ),
    "A mod belongs to a different game.",
)

MODPACK_MODS_NOT_FOUND_RESPONSE = standarts.response_spec(
    standarts.build_problem(
        404,
        title="Not Found",
        detail="Modpack or referenced mod not found.",
        code="NOT_FOUND",
    ),
    "Modpack or referenced mod not found.",
)

MODPACK_TAGS_NOT_FOUND_RESPONSE = standarts.response_spec(
    standarts.build_problem(
        404,
        title="Not Found",
        detail="Modpack or referenced tag not found.",
        code="NOT_FOUND",
    ),
    "Modpack or referenced tag not found.",
)

MODPACK_TAGS_CONFLICT_RESPONSE = standarts.response_spec(
    standarts.build_problem(
        409,
        title="Conflict",
        detail="The association is already present.",
        code="ASSOCIATION_ALREADY_EXISTS",
    ),
    "The association is already present.",
)


def _raise_modpack_not_found(request: Request) -> NoReturn:
    raise standarts.StandardAPIError(
        status_code=404,
        title="Not Found",
        detail="Modpack not found.",
        code="MODPACK_NOT_FOUND",
        instance=str(request.url),
    )


def _raise_unsupported_sort(request: Request, field: str) -> NoReturn:
    raise standarts.StandardAPIError(
        status_code=400,
        title="Bad Request",
        detail="Unsupported sort field.",
        code="UNSUPPORTED_SORT_FIELD",
        instance=str(request.url),
        context={
            "field": field,
            "allowed": [
                "name",
                "created_at",
                "updated_at",
                "source",
                "downloads",
                "rating",
                "public",
                "adult",
                "game_id",
            ],
        },
    )


def _raise_vote_right_denied(request: Request, right) -> NoReturn:
    reason_code = str(getattr(right, "reason_code", "") or "forbidden")
    detail = str(getattr(right, "reason", "") or "Forbidden")
    if reason_code in {"muted", "cooldown"}:
        raise standarts.TooEarlyError(
            detail=detail,
            instance=str(request.url),
            context={"reason_code": reason_code},
        )
    raise standarts.ForbiddenError(
        detail=detail,
        instance=str(request.url),
        context={"reason_code": reason_code},
    )


def _normalize_source_id(value: object | None) -> str | None:
    return stringify_source_id(value)


def _raise_mods_not_found(request: Request, missing_ids: list[int]) -> NoReturn:
    raise standarts.StandardAPIError(
        status_code=404,
        title="Not Found",
        detail="One or more mods were not found.",
        code="MOD_NOT_FOUND",
        instance=str(request.url),
        context={"missing_ids": missing_ids},
    )


async def _lock_mod_games(
    request: Request,
    session,
    mod_ids: list[int],
) -> dict[int, int | None]:
    if not mod_ids:
        return {}
    result = await session.execute(
        select(catalog.Mod.id, catalog.Mod.game)
        .where(catalog.Mod.id.in_(mod_ids))
        .order_by(catalog.Mod.id)
        .with_for_update()
    )
    games = {mod_id: game_id for mod_id, game_id in result.all()}
    missing_ids = [mod_id for mod_id in mod_ids if mod_id not in games]
    if missing_ids:
        _raise_mods_not_found(request, missing_ids)
    return games


async def _ensure_tags_exist(
    request: Request,
    session,
    tag_ids: list[int],
) -> None:
    if not tag_ids:
        return

    found_ids = set(
        int(tag_id)
        for tag_id in (
            await session.execute(
                select(catalog.Tag.id).where(catalog.Tag.id.in_(tag_ids))
            )
        ).scalars().all()
    )
    missing_ids = [tag_id for tag_id in tag_ids if tag_id not in found_ids]
    if missing_ids:
        raise standarts.StandardAPIError(
            status_code=404,
            title="Not Found",
            detail="One or more tags were not found.",
            code="TAG_NOT_FOUND",
            instance=str(request.url),
            context={"missing_ids": missing_ids},
        )


async def _load_modpack_vote_state(request: Request, modpack_id: int) -> tuple[int | None, int]:
    try:
        access_state = await account.check_access(request=request)
        current_vote: int | None = None
        async with account.AsyncSessionLocal() as session:
            if access_state and getattr(access_state, "authenticated", False):
                voter_id = int(getattr(access_state, "owner_id", -1) or -1)
                if voter_id >= 0:
                    current_vote = await reputation.current_vote_value(
                        session,
                        voter_id=voter_id,
                        target_type="modpack",
                        target_id=int(modpack_id),
                    )

            vote_counts = await reputation.count_vote_counts(
                session,
                target_type="modpack",
                target_ids=[modpack_id],
            )
        return current_vote, int(vote_counts.get(int(modpack_id), 0))
    except Exception:
        return None, 0


async def _load_modpack_vote_counts(modpack_ids: list[int]) -> dict[int, int]:
    if not modpack_ids:
        return {}

    try:
        async with account.AsyncSessionLocal() as session:
            return await reputation.count_vote_counts(
                session,
                target_type="modpack",
                target_ids=modpack_ids,
            )
    except Exception:
        return {}


async def _load_modpack_authors(
    session,
    modpack_ids: list[int],
) -> dict[int, dict[int, dict[str, bool]]]:
    if not modpack_ids:
        return {}

    result = await session.execute(
        select(
            account.modpack_and_author.c.modpack_id,
            account.modpack_and_author.c.user_id,
            account.modpack_and_author.c.owner,
        ).where(account.modpack_and_author.c.modpack_id.in_(modpack_ids))
    )
    authors_by_modpack: dict[int, dict[int, dict[str, bool]]] = {modpack_id: {} for modpack_id in modpack_ids}
    for modpack_id, user_id, owner in result.all():
        authors_by_modpack.setdefault(int(modpack_id), {})[int(user_id)] = {
            "owner": bool(owner),
        }
    return authors_by_modpack


async def _load_modpack_mods(
    session,
    modpack_ids: list[int],
) -> dict[int, list[ModpackModRead]]:
    if not modpack_ids:
        return {}

    result = await session.execute(
        select(
            catalog.modpacks_and_mods.c.modpack_id,
            catalog.modpacks_and_mods.c.mod_id,
            catalog.modpacks_and_mods.c.build_id,
            catalog.modpacks_and_mods.c.sort_order,
            catalog.modpacks_and_mods.c.auto_added,
            and_(*active()).label("available"),
            catalog.ModBuild.filename,
            catalog.ModBuild.size_direct,
            catalog.ModVersion.name,
        )
        .select_from(catalog.modpacks_and_mods)
        .join(catalog.ModBuild, catalog.ModBuild.id == catalog.modpacks_and_mods.c.build_id)
        .join(catalog.ModVersion, catalog.ModVersion.id == catalog.ModBuild.version_id)
        .where(catalog.modpacks_and_mods.c.modpack_id.in_(modpack_ids))
        .order_by(
            catalog.modpacks_and_mods.c.modpack_id.asc(),
            catalog.modpacks_and_mods.c.sort_order.asc(),
            catalog.modpacks_and_mods.c.mod_id.asc(),
        )
    )

    mods_by_modpack: dict[int, list[ModpackModRead]] = {modpack_id: [] for modpack_id in modpack_ids}
    for modpack_id, mod_id, build_id, sort_order, auto_added, available, filename, size, version in result.all():
        mods_by_modpack.setdefault(int(modpack_id), []).append(
            ModpackModRead(
                mod_id=int(mod_id),
                build_id=int(build_id),
                available=available,
                filename=filename if available else None,
                version_name=version if available else None,
                size_direct=size if available else None,
                sort_order=int(sort_order or 0),
                auto_added=bool(auto_added),
            )
        )
    return mods_by_modpack


async def _load_modpack_tags(
    session,
    modpack_ids: list[int],
) -> dict[int, list[TagRead]]:
    if not modpack_ids:
        return {}

    result = await session.execute(
        select(catalog.modpacks_tags.c.modpack_id, catalog.Tag)
        .join(catalog.Tag, catalog.Tag.id == catalog.modpacks_tags.c.tag_id)
        .options(joinedload(catalog.Tag.group))
        .where(catalog.modpacks_tags.c.modpack_id.in_(modpack_ids))
        .order_by(catalog.modpacks_tags.c.modpack_id, catalog.Tag.name, catalog.Tag.id)
    )
    tags_by_modpack: dict[int, list[TagRead]] = {modpack_id: [] for modpack_id in modpack_ids}
    for modpack_id, tag in result.all():
        tags_by_modpack[int(modpack_id)].append(serialize_tag(tag))
    return tags_by_modpack


async def _load_modpack_resources(
    session,
    modpack_ids: list[int],
) -> dict[int, list[ResourceRead]]:
    if not modpack_ids:
        return {}

    resources = (
        await session.execute(
            select(catalog.Resource)
            .where(
                catalog.Resource.owner_type == "modpacks",
                catalog.Resource.owner_id.in_(modpack_ids),
            )
            .order_by(
                catalog.Resource.owner_id.asc(),
                catalog.Resource.sort_order.asc(),
                catalog.Resource.id.asc(),
            )
        )
    ).scalars().all()

    resources_by_modpack: dict[int, list[ResourceRead]] = {modpack_id: [] for modpack_id in modpack_ids}
    for resource in resources:
        resource_owner_id = int(getattr(resource, "owner_id", 0) or 0)
        resources_by_modpack.setdefault(resource_owner_id, []).append(
            ResourceRead.model_validate(
                {
                    "id": int(getattr(resource, "id", 0) or 0),
                    "owner_type": str(getattr(resource, "owner_type", "")),
                    "owner_id": resource_owner_id,
                    "type": str(getattr(resource, "type", "")),
                    "sort_order": int(getattr(resource, "sort_order", 0) or 0),
                    "url": getattr(resource, "real_url", getattr(resource, "url", "")),
                    "size": (
                        int(getattr(resource, "size", 0))
                        if getattr(resource, "size", None) is not None
                        else None
                    ),
                    "created_at": getattr(resource, "date_event", None),
                    "updated_at": getattr(resource, "date_event", None),
                }
            )
        )
    return resources_by_modpack


def _normalize_modpack_sources(primary: list[str], legacy: list[str]) -> list[str]:
    return list(dict.fromkeys([*primary, *legacy]))


def _raise_unsupported_include(request: Request, field: str) -> NoReturn:
    raise standarts.StandardAPIError(
        status_code=400,
        title="Bad Request",
        detail="Unsupported include field.",
        code="UNSUPPORTED_INCLUDE_FIELD",
        instance=str(request.url),
        context={"field": field, "allowed": sorted(MODPACK_INCLUDE_FIELDS)},
    )


def _normalize_include(request: Request, include: Sequence[str]) -> set[str]:
    normalized = {item.strip() for item in include if item and item.strip()}
    unknown = normalized.difference(MODPACK_INCLUDE_FIELDS)
    if unknown:
        _raise_unsupported_include(request, sorted(unknown)[0])
    return normalized


def _serialize_modpack_base(
    row: catalog.Modpack,
    *,
    current_vote: int | None = None,
    votes_count: int = 0,
) -> dict[str, object]:
    return {
        "id": int(getattr(row, "id", 0) or 0),
        "name": str(getattr(row, "name", "") or ""),
        "short_description": getattr(row, "short_description", None),
        "description": getattr(row, "description", None),
        "source": str(getattr(row, "source", "") or ""),
        "source_id": _normalize_source_id(getattr(row, "source_id", None)),
        "game_id": row.game,
        "public": int(getattr(row, "public", 0) or 0),
        "adult": bool(getattr(row, "adult", False)),
        "rating": int(getattr(row, "rating", 0) or 0),
        "votes_count": int(votes_count),
        "current_vote": current_vote,
        "downloads": (
            int(getattr(row, "downloads", 0))
            if getattr(row, "downloads", None) is not None
            else None
        ),
        "created_at": getattr(row, "date_creation", None),
        "updated_at": getattr(row, "date_edit", None),
    }


def _serialize_modpack(
    row: catalog.Modpack,
    *,
    authors: dict[int, dict[str, bool]] | None = None,
    tags: list[TagRead] | None = None,
    resources: list[ResourceRead] | None = None,
    current_vote: int | None = None,
    votes_count: int = 0,
) -> ModpackRead:
    payload = _serialize_modpack_base(
        row,
        current_vote=current_vote,
        votes_count=votes_count,
    )
    payload["authors"] = authors
    payload["tags"] = tags
    payload["resources"] = resources
    return ModpackRead.model_validate(payload)


async def _load_modpack_games(
    session,
    game_ids: list[int],
) -> dict[int, dict[str, object]]:
    if not game_ids:
        return {}

    result = await session.execute(
        select(catalog.Game).where(catalog.Game.id.in_(game_ids))
    )
    games_by_id: dict[int, dict[str, object]] = {}
    for game in result.scalars().all():
        game_id = int(getattr(game, "id", 0) or 0)
        if game_id <= 0:
            continue
        games_by_id[game_id] = GameRead(
            id=game_id,
            name=str(getattr(game, "name", "") or ""),
            short_description=getattr(game, "short_description", None),
            description=getattr(game, "description", None),
            type=str(getattr(game, "type", "game") or "game"),
            source=str(getattr(game, "source", "local") or "local"),
            source_id=_normalize_source_id(getattr(game, "source_id", None)),
            mods_count=(
                int(getattr(game, "mods_count", 0))
                if getattr(game, "mods_count", None) is not None
                else None
            ),
            mods_downloads=(
                int(getattr(game, "mods_downloads", 0))
                if getattr(game, "mods_downloads", None) is not None
                else None
            ),
            created_at=getattr(game, "creation_date", None),
        ).model_dump(mode="json", exclude_none=True)
    return games_by_id


async def _protect_hidden_members(
    session, request: Request, modpack_id: int, selected: set[int], *, draft: bool
) -> None:
    """Check only members the caller is about to replace or discard.

    The caller holds the modpack lock. Publishing also discards its draft.
    A deleted mod may remain in draft JSON and must not strand the draft.
    """
    saved = await session.get(catalog.ModpackBuildDraft, modpack_id)
    previous = set()
    if saved:
        draft_items = Composition.model_validate_json(saved.items).items
        removed = {item.mod_id for item in draft_items} - selected
        if removed:
            previous.update(
                (
                    await session.execute(
                        select(catalog.Mod.id).where(catalog.Mod.id.in_(removed))
                    )
                )
                .scalars()
                .all()
            )
    if not draft:
        members = catalog.modpacks_and_mods.c
        previous.update(
            (
                await session.execute(
                    select(members.mod_id).where(members.modpack_id == modpack_id)
                )
            )
            .scalars()
            .all()
        )
    omitted = previous - selected
    if omitted and await visible_targets(request, omitted) != omitted:
        raise standarts.ConflictError(
            code="INACCESSIBLE_MEMBER",
            detail="Cannot replace a composition containing inaccessible mods.",
        )


def _merge_members(items, patch):
    members = {i.mod_id: i for i in items}
    if (any(i.mod_id in members for i in patch.add)
            or any(i.mod_id not in members for i in patch.update)
            or not members.keys() >= set(patch.remove)):
        raise standarts.ConflictError(code="STALE_EDIT", detail="Invalid member selection.")
    for mid in patch.remove:
        del members[mid]
    for i in patch.update:
        members[i.mod_id] = members[i.mod_id].model_copy(
            update=i.model_dump(exclude={"sort_order"}, exclude_none=True)
        )
    for i in patch.add:
        members[i.mod_id] = ModpackModUpsert(**i.model_dump(exclude={"sort_order"}))
    if len(members) > LIMITS.build.members_max:
        raise standarts.ConflictError(code="BUILD_CHECK_LIMIT", detail="Modpack size limit exceeded.")
    positions = {}
    for i in [*patch.add, *patch.update]:
        if i.sort_order is not None:
            if i.sort_order >= len(members):
                raise standarts.ConflictError(code="INVALID_ORDER", detail="Invalid final position.")
            positions[i.sort_order] = members.pop(i.mod_id)
    rest = iter(members.values())
    return [positions[n] if n in positions else next(rest)
            for n in range(len(positions) + len(members))]


async def _store_modpack_mods(session, modpack_id, items, previous, revisions):
    table = catalog.modpacks_and_mods
    removed = previous.keys() - {i.mod_id for i in items}
    if removed:
        await session.execute(delete(table).where(
            table.c.modpack_id == modpack_id, table.c.mod_id.in_(removed)
        ))
    additions, updates = [], []
    for index, item in enumerate(items):
        values = dict(build_id=item.build_id, auto_added=item.auto_added,
                      sort_order=index, checked_revision=revisions[item.mod_id])
        old = previous.get(item.mod_id)
        if old is None:
            additions.append(dict(modpack_id=modpack_id, mod_id=item.mod_id, **values))
        elif any(getattr(old, key) != value for key, value in values.items()):
            updates.append(dict(member=item.mod_id, **values))
    if updates:
        await session.execute(update(table).where(
            table.c.modpack_id == modpack_id, table.c.mod_id == bindparam("member")
        ).values({name: bindparam(name) for name in updates[0] if name != "member"}), updates)
    if additions:
        await session.execute(insert(table), additions)


@router.get(
    "/modpacks",
    dependencies=[Depends(tag_language)],
    tags=["Modpack"],
    summary="List modpacks",
    description=(
        "Returns a paginated list of modpacks.\n\n"
        "Use `show_not_public=true` together with `author_id` to include hidden modpacks "
        "that are visible to the current author context.\n\n"
        "Use filters for IDs, tags, excluded tags, source fields, game, and `include` to "
        "opt into `short_description`, `description`, `dates`, `game`, `tags`, `authors`, "
        "and `resources`."
    ),
    status_code=200,
    response_model=ModpackListResponse,
    response_model_exclude_none=True,
    response_description="Paginated modpack list.",
    responses={400: MODPACK_BAD_REQUEST_RESPONSE},
)
async def list_modpacks(
    request: Request,
    page_size: int = Query(
        default=LIMITS.page.default,
        ge=LIMITS.page.min,
        le=LIMITS.page.max,
        description="Maximum number of modpacks to return per page.",
    ),
    page: int = Query(0, ge=0, description="Zero-based page index."),
    name: str | None = Query(default=None, max_length=LIMITS.mod.name_max),
    ids: list[int] = Query(default_factory=list, description="Limit results to these modpack IDs."),
    tags: list[int] = Query(default_factory=list, description="Require all of these tag IDs."),
    excluded_tags: list[int] = Query(default_factory=list, description="Exclude any modpack that has one of these tags."),
    sources: list[str] = Query(default_factory=list, description="Source names to filter by."),
    source: list[str] = Query(default_factory=list, include_in_schema=False),
    source_ids: list[str] = Query(default_factory=list),
    author_id: int | None = Query(default=None, ge=1),
    game_id: int | None = Query(default=None, ge=1),
    public: int | None = Query(default=None, ge=0, le=2),
    adult: int = Query(default=-1, ge=-1, le=1, description="Adult content filter: -1 any, 0 false, 1 true."),
    show_not_public: bool = Query(default=False),
    sort: str = Query(
        default="downloads",
        description="Sort field, optionally prefixed with `-` for descending order.",
    ),
    include: list[ModpackIncludeField] = Query(
        default_factory=list,
        description="Additional fields to include in each modpack object.",
    ),
):
    show_not_public = bool(show_not_public and author_id is not None)
    include_set = _normalize_include(request, include)
    source_filters = _normalize_modpack_sources(sources, source)
    source_ids_normalized = [
        normalized
        for normalized in (
            _normalize_source_id(source_id) for source_id in source_ids
        )
        if normalized is not None
    ]

    try:
        sort_clause = tools.sort_modpacks(sort)
    except KeyError as exc:
        _raise_unsupported_sort(request, exc.args[0] if exc.args else str(exc))

    async with catalog.AsyncSessionLocal() as session:
        stmt = select(catalog.Modpack).where(catalog.Modpack.condition == 0)
        if ids:
            stmt = stmt.where(catalog.Modpack.id.in_(ids))
        if author_id is not None:
            stmt = stmt.where(
                catalog.Modpack.id.in_(
                    select(account.modpack_and_author.c.modpack_id).where(
                        account.modpack_and_author.c.user_id == author_id
                    )
                )
            )
        if game_id is not None:
            stmt = stmt.where(catalog.Modpack.game == game_id)
        if public in (0, 1, 2):
            stmt = stmt.where(catalog.Modpack.public == int(public))
        if adult in (0, 1):
            stmt = stmt.where(catalog.Modpack.adult == bool(adult))
        if source_filters:
            stmt = stmt.where(catalog.Modpack.source.in_(source_filters))
        if source_ids_normalized:
            stmt = stmt.where(catalog.Modpack.source_id.in_(source_ids_normalized))
        if name:
            stmt = stmt.where(catalog.Modpack.name.ilike(f"%{name.strip()}%"))
        if tags:
            for tag_id in tags:
                stmt = stmt.where(catalog.Modpack.tags.any(catalog.Tag.id == tag_id))
        if excluded_tags:
            stmt = stmt.where(
                ~select(1)
                .where(
                    catalog.modpacks_tags.c.modpack_id == catalog.Modpack.id,
                    catalog.modpacks_tags.c.tag_id.in_(excluded_tags),
                )
                .exists()
            )

        if show_not_public:
            candidate_ids = [
                int(modpack_id)
                for modpack_id in (
                    await session.execute(
                        stmt.with_only_columns(catalog.Modpack.id).order_by(None)
                    )
                ).scalars().all()
            ]
            if not candidate_ids:
                return make_list_response([], page=page, page_size=page_size, total=0)

            allowed_ids = await tools.access_modpacks(
                request=request,
                modpack_ids=candidate_ids,
                author_id=author_id,
                catalog=True,
                check_mode=True,
            )
            if not allowed_ids:
                return make_list_response([], page=page, page_size=page_size, total=0)

            stmt = stmt.where(catalog.Modpack.id.in_(allowed_ids))
        else:
            stmt = stmt.where(catalog.Modpack.public == 0)

        filtered = stmt.order_by(None).subquery()
        count_stmt = select(func.count()).select_from(filtered)
        total = int((await session.scalar(count_stmt)) or 0)
        rows = (
            await session.execute(
                stmt.order_by(sort_clause, catalog.Modpack.id.asc())
                .offset(page * page_size)
                .limit(page_size)
            )
        ).scalars().all()

        modpack_ids = [int(row.id) for row in rows]
        authors = await _load_modpack_authors(session, modpack_ids) if "authors" in include_set else {}
        loaded_tags = (
            await _load_modpack_tags(session, modpack_ids)
            if "tags" in include_set
            else {}
        )
        resources = await _load_modpack_resources(session, modpack_ids) if "resources" in include_set else {}
        games_by_id = (
            await _load_modpack_games(
                session,
                [int(getattr(row, "game", 0) or 0) for row in rows if getattr(row, "game", None) is not None],
            )
            if "game" in include_set
            else {}
        )
        vote_counts = await _load_modpack_vote_counts(modpack_ids)

    items: list[dict[str, object]] = []
    for row in rows:
        payload = _serialize_modpack_base(row, votes_count=vote_counts.get(int(row.id), 0))

        if "short_description" not in include_set:
            payload.pop("short_description", None)
        if "description" not in include_set:
            payload.pop("description", None)
        if "dates" not in include_set:
            payload.pop("created_at", None)
            payload.pop("updated_at", None)

        if "game" in include_set:
            game_id = int(getattr(row, "game", 0) or 0) if getattr(row, "game", None) is not None else None
            if game_id is not None and game_id in games_by_id:
                payload["game"] = games_by_id[game_id]
            else:
                payload.pop("game", None)
        else:
            payload.pop("game", None)

        if "tags" in include_set:
            payload["tags"] = loaded_tags.get(int(row.id))
        else:
            payload.pop("tags", None)

        if "authors" in include_set:
            payload["authors"] = authors.get(int(row.id))
        else:
            payload.pop("authors", None)

        if "resources" in include_set:
            payload["resources"] = resources.get(int(row.id))
        else:
            payload.pop("resources", None)

        items.append(
            ModpackRead.model_validate(payload).model_dump(mode="json", exclude_none=True)
        )
    return make_list_response(items, page=page, page_size=page_size, total=total)


@router.get(
    "/modpacks/{modpack_id}",
    dependencies=[Depends(tag_language)],
    tags=["Modpack"],
    summary="Get modpack",
    description=(
        "Returns a modpack by ID, including its authors, tags, resources, and current vote state "
        "when available."
    ),
    status_code=200,
    response_model=ModpackRead,
    response_model_exclude_none=True,
    response_description="Modpack resource.",
    responses={404: MODPACK_NOT_FOUND_RESPONSE},
)
async def get_modpack(
    request: Request,
    modpack_id: int,
) -> ModpackRead:
    async with catalog.AsyncSessionLocal() as session:
        row = await session.get(catalog.Modpack, modpack_id)
        if row is None:
            _raise_modpack_not_found(request)

        if row.public > 0 or int(getattr(row, "condition", 0) or 0) != 0:
            await tools.access_modpacks(request=request, modpack_ids=[modpack_id])

        authors = await _load_modpack_authors(session, [modpack_id])
        tags = await _load_modpack_tags(session, [modpack_id])
        resources = await _load_modpack_resources(session, [modpack_id])

    current_vote, votes_count = await _load_modpack_vote_state(request, modpack_id)
    return _serialize_modpack(
        row,
        authors=authors.get(modpack_id),
        tags=tags.get(modpack_id),
        resources=resources.get(modpack_id),
        current_vote=current_vote,
        votes_count=votes_count,
    )


async def _separate_mods(session, request, build_ids):
    if not build_ids:
        return {}
    rows = (await session.execute(separate_requirements(build_ids))).all()
    names = {mid: name for _, _, mid, name in rows}
    visible = await visible_targets(request, list(names)) if names else set()
    return {mid: name for mid, name in names.items() if mid in visible}


@router.get(
    "/modpacks/{modpack_id}/mods",
    tags=["Modpack", "Build"],
    summary="Get modpack mods",
    description="Return visible pins in load order. Unpublished files retain their pin with available=false and no file metadata. Reading a private draft requires edit permission.",
    status_code=200,
    response_model=ModpackModsRead,
    response_model_exclude_none=True,
    response_description="Stored modpack mods.",
    responses={
        401: standarts.UNAUTHORIZED_RESPONSE_SPEC,
        403: standarts.FORBIDDEN_RESPONSE_SPEC,
        404: MODPACK_NOT_FOUND_RESPONSE,
        422: CHECK_ERRORS[422],
    },
)
async def get_modpack_mods(
    request: Request, modpack_id: Id, draft: bool = False
) -> ModpackModsRead:
    async with catalog.AsyncSessionLocal() as session:
        row = await session.get(catalog.Modpack, modpack_id)
        if row is None:
            _raise_modpack_not_found(request)

        if row.public > 0 or int(getattr(row, "condition", 0) or 0) != 0:
            await tools.access_modpacks(request=request, modpack_ids=[modpack_id])

        if draft:
            await tools.access_modpacks(
                request=request, modpack_ids=[modpack_id], edit=True
            )
            saved = await session.get(catalog.ModpackBuildDraft, modpack_id)
            if not saved:
                raise standarts.NotFoundError(detail="No composition draft.")
            members = Composition.model_validate_json(saved.items).items
            published = set(
                await session.scalars(
                    select(catalog.ModBuild.id)
                    .join(catalog.ModVersion, catalog.ModVersion.id == catalog.ModBuild.version_id)
                    .where(catalog.ModBuild.id.in_([i.build_id for i in members]), *active())
                )
            )
            items = [
                ModpackModRead(
                    **item.model_dump(), sort_order=i, available=item.build_id in published
                )
                for i, item in enumerate(members)
            ]
        else:
            items = (await _load_modpack_mods(session, [modpack_id])).get(
                modpack_id, []
            )
        visible = await visible_targets(request, [item.mod_id for item in items])
        items = [item for item in items if item.mod_id in visible]
        for index, item in enumerate(items):
            item.sort_order = index
        return ModpackModsRead(
            modpack_id=modpack_id, revision=row.composition_revision, items=items,
            install_separately=await _separate_mods(
                session, request, [i.build_id for i in items if i.available]
            ),
        )


@router.get(
    "/modpacks/{modpack_id}/tags",
    dependencies=[Depends(tag_language)],
    tags=["Modpack", "Tag"],
    summary="List modpack tags",
    description="Returns all tags attached to a modpack.",
    status_code=200,
    response_model=TagListResponse,
    response_model_exclude_none=True,
    response_description="Stored modpack tags.",
    responses={404: MODPACK_NOT_FOUND_RESPONSE},
)
async def get_modpack_tags(request: Request, modpack_id: int) -> dict[str, object]:
    async with catalog.AsyncSessionLocal() as session:
        row = await session.get(catalog.Modpack, modpack_id)
        if row is None:
            _raise_modpack_not_found(request)

        if row.public > 0 or int(getattr(row, "condition", 0) or 0) != 0:
            await tools.access_modpacks(request=request, modpack_ids=[modpack_id])

        tags = await _load_modpack_tags(session, [modpack_id])

    items = [tag.model_dump(mode="json", exclude_none=True) for tag in tags.get(modpack_id, [])]
    return make_list_response(items, page=0, page_size=max(len(items), 1), total=len(items))


@router.post(
    "/modpacks/{modpack_id}/tags/{tag_id}",
    tags=["Modpack", "Tag"],
    summary="Add modpack tag",
    description="Associates a tag with a modpack.",
    status_code=204,
    responses={
        401: standarts.UNAUTHORIZED_RESPONSE_SPEC,
        403: standarts.FORBIDDEN_RESPONSE_SPEC,
        404: MODPACK_TAGS_NOT_FOUND_RESPONSE,
        409: MODPACK_TAGS_CONFLICT_RESPONSE,
    },
)
async def add_modpack_tag(request: Request, modpack_id: int, tag_id: int):
    await tools.access_modpacks(request=request, modpack_ids=[modpack_id], edit=True)

    async with catalog.AsyncSessionLocal() as session:
        modpack = await session.get(catalog.Modpack, modpack_id, with_for_update=True)
        if modpack is None:
            _raise_modpack_not_found(request)
        await _ensure_tags_exist(request, session, [tag_id])
        tag_game = await session.scalar(select(catalog.Tag.game_id).where(catalog.Tag.id == tag_id))
        if tag_game != modpack.game:
            raise standarts.ConflictError(detail="Tag belongs to another game.", code="TAG_GAME_MISMATCH", instance=str(request.url))

        exists = await session.execute(
            select(catalog.modpacks_tags).where(
                catalog.modpacks_tags.c.modpack_id == modpack_id,
                catalog.modpacks_tags.c.tag_id == tag_id,
            )
        )
        if exists.first() is not None:
            raise standarts.StandardAPIError(
                status_code=409,
                title="Conflict",
                detail="The association is already present.",
                code="ASSOCIATION_ALREADY_EXISTS",
                instance=str(request.url),
            )

        await session.execute(
            insert(catalog.modpacks_tags).values(modpack_id=modpack_id, tag_id=tag_id, game_id=modpack.game)
        )
        await session.commit()

    return Response(status_code=204)


@router.delete(
    "/modpacks/{modpack_id}/tags/{tag_id}",
    tags=["Modpack", "Tag"],
    summary="Remove modpack tag",
    description="Removes a tag association from a modpack.",
    status_code=204,
    responses={
        401: standarts.UNAUTHORIZED_RESPONSE_SPEC,
        403: standarts.FORBIDDEN_RESPONSE_SPEC,
        404: MODPACK_TAGS_NOT_FOUND_RESPONSE,
    },
)
async def delete_modpack_tag(request: Request, modpack_id: int, tag_id: int):
    await tools.access_modpacks(request=request, modpack_ids=[modpack_id], edit=True)

    async with catalog.AsyncSessionLocal() as session:
        modpack = await session.get(catalog.Modpack, modpack_id)
        if modpack is None:
            _raise_modpack_not_found(request)
        await _ensure_tags_exist(request, session, [tag_id])

        await session.execute(
            delete(catalog.modpacks_tags).where(
                catalog.modpacks_tags.c.modpack_id == modpack_id,
                catalog.modpacks_tags.c.tag_id == tag_id,
            )
        )
        await session.commit()

    return Response(status_code=204)


@router.patch(
    "/modpacks/{modpack_id}/mods",
    tags=["Modpack", "Build"],
    summary="Edit modpack mods",
    description="Apply changes to the published composition or private draft. Positions are zero-based in the final list. Omitted positions preserve relative order. New members append by default.",
    status_code=200,
    response_model=ModpackModsRead,
    response_model_exclude_none=True,
    response_description="Updated modpack mods.",
    responses={
        **CHECK_ERRORS,
        404: MODPACK_MODS_NOT_FOUND_RESPONSE,
        409: MODPACK_GAME_MISMATCH_RESPONSE,
    },
)
async def patch_modpack_mods(
    request: Request,
    modpack_id: Id,
    payload: ModpackModsPatch,
    draft: bool = False,
) -> ModpackModsRead:
    await tools.access_modpacks(request=request, modpack_ids=[modpack_id], edit=True)

    async with admission(request), catalog.AsyncSessionLocal() as session:
        row = await session.get(catalog.Modpack, modpack_id, with_for_update=True)
        if row is None:
            _raise_modpack_not_found(request)
        if row.composition_revision != payload.revision:
            raise standarts.ConflictError(code="STALE_EDIT", detail="Reload the composition.")
        revision = row.composition_revision = payload.revision + 1
        table = catalog.modpacks_and_mods
        previous = {i.mod_id: i for i in (await session.execute(
            select(table).where(table.c.modpack_id == modpack_id)
            .order_by(table.c.sort_order, table.c.mod_id).with_for_update()
        )).all()}
        saved = await session.get(catalog.ModpackBuildDraft, modpack_id, with_for_update=True) if draft else None
        base = Composition.model_validate_json(saved.items).items if saved else [
            ModpackModUpsert(mod_id=i.mod_id, build_id=i.build_id, auto_added=i.auto_added)
            for i in previous.values()
        ]
        normalized_items = _merge_members(base, payload)
        mod_ids = [item.mod_id for item in normalized_items]
        if len({i.build_id for i in normalized_items}) != len(mod_ids):
            raise standarts.ConflictError(code="DUPLICATE_MOD", detail="Select one file per mod.")
        if mod_ids:
            await tools.access_mods(request=request, mods_ids=mod_ids)
        games = await _lock_mod_games(request, session, mod_ids)
        mismatches = [mod_id for mod_id, game_id in games.items() if game_id != row.game]
        if mismatches:
            raise standarts.ConflictError(
                detail="All mods in the modpack must belong to its game.",
                code="MODPACK_MOD_GAME_MISMATCH",
                instance=str(request.url),
                context={"game_id": row.game, "mod_ids": mismatches},
            )
        await _protect_hidden_members(
            session, request, modpack_id, set(mod_ids), draft=draft
        )
        revisions = {}
        if mod_ids:
            build = catalog.ModBuild
            version = catalog.ModVersion
            files = {i.id: i for i in (await session.execute(
                select(build.id, build.mod_id, build.edit_revision)
                .join(version, version.id == build.version_id).where(
                    build.id.in_([i.build_id for i in normalized_items]),
                    build.game_id == row.game, *active()
                )
            )).all()}
            if any(i.build_id not in files or files[i.build_id].mod_id != i.mod_id
                   for i in normalized_items):
                raise standarts.ConflictError(
                    code="BUILD_MOD_MISMATCH", detail="Invalid or unavailable build."
                )
            revisions = {i.mod_id: i.edit_revision for i in files.values()}
        if mod_ids and not draft:
            affected = set(payload.remove)
            affected.update(i.mod_id for i in payload.update if i.sort_order is not None)
            affected.update(i.mod_id for i in normalized_items if i.mod_id not in previous
                            or previous[i.mod_id].build_id != i.build_id
                            or previous[i.mod_id].checked_revision != revisions[i.mod_id])
            report = await check(
                session,
                request,
                CheckBuilds(
                    game_id=row.game, build_ids=[i.build_id for i in normalized_items]
                ),
                authorized_mods=set(mod_ids), affected=affected,
            )
            if report["status"] == "incomplete":
                raise standarts.ConflictError(
                    code="BUILD_CHECK_LIMIT", detail="Could not finish verification."
                )
            if [(n["mod_id"], n["build_id"]) for n in report["nodes"]] != [
                (i.mod_id, i.build_id) for i in normalized_items
            ]:
                raise standarts.ConflictError(
                    code="BUILD_MOD_MISMATCH",
                    detail="Build belongs to a different mod.",
                )
            if report["status"] != "ok":
                raise standarts.ConflictError(
                    code="INVALID_COMPOSITION",
                    detail="Fix build requirements before publishing.",
                    context={"errors": report["errors"]},
                )
        separate = await _separate_mods(session, request, [i.build_id for i in normalized_items])
        if draft:
            await session.merge(
                catalog.ModpackBuildDraft(
                    modpack_id=modpack_id, items=Composition(items=normalized_items).model_dump_json()
                )
            )
            await session.commit()
            return ModpackModsRead(
                revision=revision, modpack_id=modpack_id, install_separately=separate,
                items=[
                    ModpackModRead(**i.model_dump(), sort_order=index, available=True)
                    for index, i in enumerate(normalized_items)
                ],
            )
        await _store_modpack_mods(session, modpack_id, normalized_items, previous, revisions)
        await session.execute(
            delete(catalog.ModpackBuildDraft).where(
                catalog.ModpackBuildDraft.modpack_id == modpack_id
            )
        )
        mods = await _load_modpack_mods(session, [modpack_id])
        await session.commit()

    return ModpackModsRead(revision=revision, modpack_id=modpack_id, install_separately=separate, items=mods.get(modpack_id, []))


@router.put(
    "/modpacks/{modpack_id}/rating",
    tags=["Modpack"],
    summary="Rate modpack",
    description=(
        "Sets the current user's vote for a modpack. Votes update the stored approval "
        "percentage in the database."
    ),
    status_code=200,
    response_model=ModpackRatingRead,
    response_model_exclude_none=True,
    response_description="Updated modpack rating.",
    responses={
        401: standarts.UNAUTHORIZED_RESPONSE_SPEC,
        403: standarts.FORBIDDEN_RESPONSE_SPEC,
        404: MODPACK_NOT_FOUND_RESPONSE,
    },
)
async def put_modpack_rating(
    request: Request,
    modpack_id: int,
    payload: RatingVoteUpsert,
) -> ModpackRatingRead:
    vote_access = await tools.access_vote_for_reputation(request=request)
    if not vote_access.vote_for_reputation.value:
        _raise_vote_right_denied(request, vote_access.vote_for_reputation)

    async with account.AsyncSessionLocal() as session:
        if await session.get(catalog.Modpack, modpack_id) is None:
            _raise_modpack_not_found(request)
    await tools.access_modpacks(request=request, modpack_ids=[modpack_id], catalog=True)

    async with account.AsyncSessionLocal() as session:
        modpack = await session.get(catalog.Modpack, modpack_id, with_for_update=True)
        if modpack is None:
            _raise_modpack_not_found(request)

        summary = await reputation.apply_modpack_vote(
            session,
            voter_id=int(vote_access.owner_id),
            modpack=modpack,
            value=int(payload.value),
        )
        await session.commit()
        return ModpackRatingRead(
            modpack_id=modpack_id,
            rating=summary.rating,
            votes_count=summary.votes_count,
        )


@router.post(
    "/modpacks",
    tags=["Modpack"],
    summary="Create modpack",
    description="Creates a new modpack draft or published entry, returning its tags and resources collections.",
    status_code=201,
    response_model=ModpackRead,
    response_model_exclude_none=True,
    response_description="Created modpack resource.",
    responses={
        401: standarts.UNAUTHORIZED_RESPONSE_SPEC,
        403: standarts.FORBIDDEN_RESPONSE_SPEC,
        404: GAME_NOT_FOUND_RESPONSE,
        409: MODPACK_CONFLICT_RESPONSE,
    },
)
async def create_modpack(
    response: Response,
    request: Request,
    payload: ModpackCreate,
) -> ModpackRead:
    access_result = await tools.access_modpack_add(request=request)
    required_right = access_result.anonymous_add if payload.without_author else access_result.add
    tools.require_access_right(request, access_result, required_right)

    candidate_source_id = _normalize_source_id(payload.source_id)
    async with catalog.AsyncSessionLocal() as session:
        await require_active_game(session, payload.game_id, request)
        if candidate_source_id is not None and payload.source != "local":
            existing = await session.scalar(
                select(catalog.Modpack.id).where(
                    catalog.Modpack.source == payload.source,
                    catalog.Modpack.source_id == candidate_source_id,
                    catalog.Modpack.condition == 0,
                )
            )
            if existing is not None:
                raise standarts.StandardAPIError(
                    status_code=409,
                    title="Conflict",
                    detail="Modpack source already exists.",
                    code="MODPACK_SOURCE_ALREADY_EXISTS",
                    instance=str(request.url),
                    context={"source": payload.source, "source_id": candidate_source_id},
                )

        modpack = catalog.Modpack(
            name=payload.name,
            short_description=payload.short_description,
            description=payload.description,
            condition=0,
            public=payload.public,
            adult=payload.adult,
            rating=0,
            downloads=0,
            date_creation=datetime.datetime.now(),
            date_edit=datetime.datetime.now(),
            source=payload.source,
            source_id=candidate_source_id,
            game=payload.game_id,
        )
        session.add(modpack)
        await session.flush()

        authors: dict[int, dict[str, bool]] | None = None
        if not payload.without_author and access_result.owner_id >= 0:
            await session.execute(
                insert(account.modpack_and_author).values(
                    modpack_id=modpack.id,
                    user_id=access_result.owner_id,
                    owner=True,
                )
            )
            authors = {int(access_result.owner_id): {"owner": True}}

        await session.commit()
        response.headers["Location"] = f"/modpacks/{modpack.id}"
        return _serialize_modpack(modpack, authors=authors, tags=[], resources=[])


@router.patch(
    "/modpacks/{modpack_id}",
    tags=["Modpack"],
    summary="Update modpack",
    description="Updates an existing modpack and returns its tags and resources collections.",
    status_code=200,
    response_model=ModpackRead,
    response_model_exclude_none=True,
    response_description="Updated modpack resource.",
    responses={
        401: standarts.UNAUTHORIZED_RESPONSE_SPEC,
        403: standarts.FORBIDDEN_RESPONSE_SPEC,
        404: MODPACK_NOT_FOUND_RESPONSE,
        409: MODPACK_CONFLICT_RESPONSE,
    },
)
async def patch_modpack(
    request: Request,
    modpack_id: int,
    payload: ModpackPatch,
) -> ModpackRead:
    await tools.access_modpacks(request=request, modpack_ids=[modpack_id], edit=True)

    data = payload.model_dump(exclude_unset=True)
    ensure_non_empty_patch(data)
    ensure_fields_not_none(
        request,
        data,
        ("name", "source", "public", "adult", "game_id"),
        detail="Modpack patch fields cannot be null.",
    )

    if "name" in data:
        if len(str(data["name"])) > LIMITS.mod.name_max:
            raise standarts.PayloadTooLargeError(
                detail="Name is too long.",
                instance=str(request.url),
            )
        if len(str(data["name"])) < LIMITS.mod.name_min:
            raise standarts.PreconditionRequiredError(
                detail="Name is too short.",
                instance=str(request.url),
            )
    if "short_description" in data and len(re.sub(r"\s+", " ", str(data["short_description"]))) > LIMITS.mod.short_desc_max:
        raise standarts.PayloadTooLargeError(
            detail="Short description is too long.",
            instance=str(request.url),
        )
    if "description" in data and len(re.sub(r"\s+", " ", str(data["description"]))) > LIMITS.mod.desc_max:
        raise standarts.PayloadTooLargeError(
            detail="Description is too long.",
            instance=str(request.url),
        )

    async with catalog.AsyncSessionLocal() as session:
        row = await session.get(catalog.Modpack, modpack_id, with_for_update=True)
        if row is None:
            _raise_modpack_not_found(request)
        if "game_id" in data and data["game_id"] != row.game:
            await tools.require_game_edit(request, data["game_id"])
            await require_active_game(session, data["game_id"], request)
            tag_id = await session.scalar(
                select(catalog.modpacks_tags.c.tag_id)
                .where(catalog.modpacks_tags.c.modpack_id == modpack_id)
                .limit(1)
            )
            if tag_id is not None:
                raise standarts.ConflictError(
                    detail="Remove the modpack's tags before changing its game.",
                    code="TAG_GAME_MISMATCH",
                    instance=str(request.url),
                )
            mod_id = await session.scalar(
                select(catalog.modpacks_and_mods.c.mod_id)
                .where(catalog.modpacks_and_mods.c.modpack_id == modpack_id)
                .limit(1)
            )
            draft = await session.get(catalog.ModpackBuildDraft, modpack_id)
            if mod_id is not None or (
                draft and Composition.model_validate_json(draft.items).items
            ):
                raise standarts.ConflictError(
                    detail="Remove the modpack's mods before changing its game.",
                    code="MODPACK_GAME_HAS_MODS",
                    instance=str(request.url),
                )

        current_source = str(getattr(row, "source", "local") or "local")
        current_source_id = _normalize_source_id(getattr(row, "source_id", None))
        if "source" in data or "source_id" in data:
            candidate_source = str(data.get("source", current_source))
            candidate_source_id = _normalize_source_id(data.get("source_id", current_source_id))
            if candidate_source_id is not None and candidate_source != "local":
                existing = await session.scalar(
                    select(catalog.Modpack.id).where(
                        catalog.Modpack.id != modpack_id,
                        catalog.Modpack.source == candidate_source,
                        catalog.Modpack.source_id == candidate_source_id,
                        catalog.Modpack.condition == 0,
                    )
                )
                if existing is not None:
                    raise standarts.StandardAPIError(
                        status_code=409,
                        title="Conflict",
                        detail="Modpack source already exists.",
                        code="MODPACK_SOURCE_ALREADY_EXISTS",
                        instance=str(request.url),
                        context={"source": candidate_source, "source_id": candidate_source_id},
                    )
            row.source = candidate_source
            row.source_id = candidate_source_id

        for key, value in data.items():
            if key == "game_id":
                row.game = int(value)
            elif key == "public":
                row.public = int(value)
            elif key == "adult":
                row.adult = bool(value)
            elif key == "name":
                row.name = str(value)
            elif key == "short_description":
                row.short_description = value if value is None else str(value)
            elif key == "description":
                row.description = value if value is None else str(value)

        row.date_edit = datetime.datetime.now()
        authors = await _load_modpack_authors(session, [modpack_id])
        tags = await _load_modpack_tags(session, [modpack_id])
        resources = await _load_modpack_resources(session, [modpack_id])
        await session.commit()
        return _serialize_modpack(
            row,
            authors=authors.get(modpack_id),
            tags=tags.get(modpack_id),
            resources=resources.get(modpack_id),
        )


@router.delete(
    "/modpacks/{modpack_id}",
    tags=["Modpack"],
    summary="Delete modpack",
    description="Deletes a modpack and its author links.",
    status_code=204,
    responses={
        401: standarts.UNAUTHORIZED_RESPONSE_SPEC,
        403: standarts.FORBIDDEN_RESPONSE_SPEC,
        404: MODPACK_NOT_FOUND_RESPONSE,
    },
)
async def delete_modpack(request: Request, modpack_id: int) -> Response:
    modpack_access = await tools.access_modpack_action(
        request=request,
        modpack_id=modpack_id,
    )
    if not modpack_access.authenticated:
        raise standarts.UnauthorizedError(instance=str(request.url))
    if not modpack_access.delete.value:
        raise standarts.ForbiddenError(
            detail=modpack_access.delete.reason,
            instance=str(request.url),
            context={"reason_code": modpack_access.delete.reason_code},
        )

    async with catalog.AsyncSessionLocal() as session:
        row = await session.get(catalog.Modpack, modpack_id)
        if row is None:
            _raise_modpack_not_found(request)

        if not await tools.delete_resources(owner_type="modpacks", owner_id=modpack_id):
            raise standarts.InternalServerError(
                detail="Failed to delete modpack resources.",
                instance=str(request.url),
                code="RESOURCE_DELETE_FAILED",
            )
        await session.execute(
            delete(account.modpack_and_author).where(
                account.modpack_and_author.c.modpack_id == modpack_id
            )
        )
        await session.execute(
            delete(catalog.modpacks_tags).where(
                catalog.modpacks_tags.c.modpack_id == modpack_id
            )
        )
        await session.execute(delete(catalog.Modpack).where(catalog.Modpack.id == modpack_id))
        await session.commit()

    return Response(status_code=204)


@router.put(
    "/modpacks/{modpack_id}/authors/{author_id}",
    tags=["Modpack", "Author"],
    summary="Set modpack author",
    description="Creates or updates a modpack author assignment.",
    status_code=204,
)
async def put_modpack_author(request: Request, modpack_id: int, author_id: int, payload: ModAuthorUpsert):
    modpack_access = await tools.access_modpack_action(
        request=request,
        modpack_id=modpack_id,
        author_id=author_id,
        mode=payload.owner,
    )
    if not modpack_access.authenticated:
        raise standarts.UnauthorizedError(instance=str(request.url))
    if not modpack_access.edit.authors.value:
        raise standarts.ForbiddenError(
            detail=modpack_access.edit.authors.reason,
            instance=str(request.url),
            context={"reason_code": modpack_access.edit.authors.reason_code},
        )

    async with catalog.AsyncSessionLocal() as session:
        modpack = await session.get(catalog.Modpack, modpack_id)
        if modpack is None:
            _raise_modpack_not_found(request)

    async with account.AsyncSessionLocal() as session:
        if await session.get(catalog.Modpack, modpack_id, with_for_update=True) is None:
            _raise_modpack_not_found(request)
        user = await session.get(account.Account, author_id)
        if user is None:
            raise standarts.NotFoundError(detail="User not found", instance=str(request.url))

        relation_owner = await session.scalar(
            select(account.modpack_and_author.c.owner).where(
                account.modpack_and_author.c.modpack_id == modpack_id,
                account.modpack_and_author.c.user_id == author_id,
            )
        )

        if payload.owner:
            await session.execute(
                update(account.modpack_and_author)
                .where(account.modpack_and_author.c.modpack_id == modpack_id)
                .where(account.modpack_and_author.c.user_id != author_id)
                .values(owner=False)
            )

        if relation_owner is None:
            await session.execute(
                insert(account.modpack_and_author).values(
                    modpack_id=modpack_id,
                    user_id=author_id,
                    owner=bool(payload.owner),
                )
            )
        else:
            await session.execute(
                update(account.modpack_and_author)
                .where(account.modpack_and_author.c.modpack_id == modpack_id)
                .where(account.modpack_and_author.c.user_id == author_id)
                .values(owner=bool(payload.owner))
            )

        await session.commit()

    return Response(status_code=204)


@router.delete(
    "/modpacks/{modpack_id}/authors/{author_id}",
    tags=["Modpack", "Author"],
    summary="Remove modpack author",
    description="Removes a modpack author assignment.",
    status_code=204,
)
async def delete_modpack_author(request: Request, modpack_id: int, author_id: int):
    modpack_access = await tools.access_modpack_action(
        request=request,
        modpack_id=modpack_id,
        author_id=author_id,
        mode=False,
    )
    if not modpack_access.authenticated:
        raise standarts.UnauthorizedError(instance=str(request.url))
    if not modpack_access.edit.authors.value:
        raise standarts.ForbiddenError(
            detail=modpack_access.edit.authors.reason,
            instance=str(request.url),
            context={"reason_code": modpack_access.edit.authors.reason_code},
        )

    async with catalog.AsyncSessionLocal() as session:
        modpack = await session.get(catalog.Modpack, modpack_id)
        if modpack is None:
            _raise_modpack_not_found(request)

    async with account.AsyncSessionLocal() as session:
        if await session.get(catalog.Modpack, modpack_id, with_for_update=True) is None:
            _raise_modpack_not_found(request)
        user = await session.get(account.Account, author_id)
        if user is None:
            raise standarts.NotFoundError(detail="User not found", instance=str(request.url))

        relation_owner = await session.scalar(
            select(account.modpack_and_author.c.owner).where(
                account.modpack_and_author.c.modpack_id == modpack_id,
                account.modpack_and_author.c.user_id == author_id,
            )
        )

        if relation_owner is not None:
            await session.execute(
                delete(account.modpack_and_author).where(
                    account.modpack_and_author.c.modpack_id == modpack_id,
                    account.modpack_and_author.c.user_id == author_id,
                )
            )

        await session.commit()

    return Response(status_code=204)
