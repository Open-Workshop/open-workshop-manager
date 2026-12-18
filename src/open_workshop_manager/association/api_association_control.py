"""Association mutation routes."""

from __future__ import annotations

from fastapi import APIRouter, Query, Request, Response
from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from open_workshop_manager import permissions, standarts, tools
from open_workshop_manager.api_helpers import make_list_response
from open_workshop_manager.api_models import (
    GameModeratorRead,
    GameModeratorUpsert,
    ListResponse,
    ModAuthorUpsert,
    ModDependencyUpsert,
)
from open_workshop_manager.sql_logic import sql_account as account
from open_workshop_manager.sql_logic import sql_catalog as catalog

router = APIRouter()


@router.get("/games/{game_id}/mod-moderators", tags=["Game", "Moderation"],
            summary="List game mod moderators",
            description="Lists accounts with an explicitly assigned mod moderation role for this game. Requires an administrator.",
            response_model=ListResponse[GameModeratorRead])
async def list_game_mod_moderators(request: Request, game_id: int, page: int = Query(0, ge=0), page_size: int = Query(50, ge=1, le=100)):
    await tools.access_admin(request)
    async with catalog.AsyncSessionLocal() as session:
        if await session.get(catalog.Game, game_id) is None:
            raise standarts.NotFoundError(detail="Game not found.", instance=str(request.url))
        total = await session.scalar(select(func.count()).select_from(account.game_mod_moderators).where(
            account.game_mod_moderators.c.game_id == game_id
        ))
        rows = (await session.execute(select(account.game_mod_moderators).where(
            account.game_mod_moderators.c.game_id == game_id
        ).order_by(account.game_mod_moderators.c.user_id).offset(page * page_size).limit(page_size))).mappings().all()
        return make_list_response([dict(row) for row in rows], page=page, page_size=page_size, total=total or 0)


@router.put("/games/{game_id}/mod-moderators/{user_id}", tags=["Game", "Moderation"],
            summary="Assign game mod moderator",
            description="Assigns a revocable mod moderation role for one game. Requires an administrator.", status_code=204)
async def put_game_mod_moderator(request: Request, game_id: int, user_id: int, payload: GameModeratorUpsert):
    await tools.access_admin(request)
    async with catalog.AsyncSessionLocal() as session:
        from open_workshop_manager.games.deletion import require_active_game

        await require_active_game(session, game_id, request)
        user = await session.get(account.Account, user_id)
        if user is None or not user.username:
            raise standarts.NotFoundError(detail="User not found.", instance=str(request.url))
        role = (await permissions.configured_rights_set(session, "game_moderator") if payload.rights_set_id is None
                else await session.get(account.RightsSet, payload.rights_set_id))
        if role is None:
            raise standarts.NotFoundError(detail="Rights set not found.", instance=str(request.url))
        try:
            override = await permissions.validate_rules(session, payload.permissions_override)
            if any(not (code.startswith("mod:") and code.endswith(":game")) for code in permissions.parse_rules(override)):
                raise ValueError("Game moderation overrides must use mod permissions scoped to game")
        except ValueError as exc:
            raise standarts.BadRequestError(detail=str(exc), instance=str(request.url)) from exc
        existing = await session.scalar(select(account.game_mod_moderators.c.user_id).where(
            account.game_mod_moderators.c.game_id == game_id, account.game_mod_moderators.c.user_id == user_id
        ))
        values = {"rights_set_id": role.id, "permissions_override": override or None}
        if existing is None:
            await session.execute(insert(account.game_mod_moderators).values(game_id=game_id, user_id=user_id, **values))
        else:
            await session.execute(update(account.game_mod_moderators).where(
                account.game_mod_moderators.c.game_id == game_id, account.game_mod_moderators.c.user_id == user_id
            ).values(**values))
        await session.commit()
    return Response(status_code=204)


@router.delete("/games/{game_id}/mod-moderators/{user_id}", tags=["Game", "Moderation"],
               summary="Revoke game mod moderator",
               description="Revokes an account's explicit mod moderation role for one game. Requires an administrator.", status_code=204)
async def delete_game_mod_moderator(request: Request, game_id: int, user_id: int):
    await tools.access_admin(request)
    async with catalog.AsyncSessionLocal() as session:
        from open_workshop_manager.games.deletion import require_active_game

        await require_active_game(session, game_id, request)
        await session.execute(delete(account.game_mod_moderators).where(
            account.game_mod_moderators.c.game_id == game_id, account.game_mod_moderators.c.user_id == user_id
        ))
        await session.commit()
    return Response(status_code=204)


@router.put(
    "/games/{game_id}/authors/{author_id}",
    tags=["Association", "Game", "Author"],
    summary="Set game author or transfer ownership",
    description="Add an author or transfer ownership. The game owner or an account with authorship management permission can perform this operation.",
    status_code=204,
)
async def put_game_author(request: Request, game_id: int, author_id: int, payload: ModAuthorUpsert):
    access = await tools.access_game_action(request=request, game_id=game_id)
    tools.require_access_right(request, access, access.edit.authors)
    async with catalog.AsyncSessionLocal() as session:
        from open_workshop_manager.games.deletion import require_active_game

        await require_active_game(session, game_id, request)
        if await session.get(account.Account, author_id) is None:
            raise standarts.NotFoundError(detail="User not found", instance=str(request.url))
        relation = await session.scalar(select(account.game_and_author.c.owner).where(
            account.game_and_author.c.game_id == game_id,
            account.game_and_author.c.user_id == author_id,
        ))
        if relation is True and not payload.owner:
            raise standarts.ConflictError(detail="Transfer ownership before removing the owner role.", code="GAME_OWNER_REQUIRED", instance=str(request.url))
        if payload.owner:
            await session.execute(update(account.game_and_author).where(
                account.game_and_author.c.game_id == game_id,
                account.game_and_author.c.user_id != author_id,
            ).values(owner=False))
        if relation is None:
            await session.execute(insert(account.game_and_author).values(game_id=game_id, user_id=author_id, owner=payload.owner))
        else:
            await session.execute(update(account.game_and_author).where(
                account.game_and_author.c.game_id == game_id,
                account.game_and_author.c.user_id == author_id,
            ).values(owner=payload.owner))
        await session.commit()
    return Response(status_code=204)


@router.delete(
    "/games/{game_id}/authors/{author_id}",
    tags=["Association", "Game", "Author"],
    summary="Remove game author",
    description="Remove an author. Transfer ownership first if this account is the game owner.",
    status_code=204,
)
async def delete_game_author(request: Request, game_id: int, author_id: int):
    access = await tools.access_game_action(request=request, game_id=game_id)
    tools.require_access_right(request, access, access.edit.authors)
    async with catalog.AsyncSessionLocal() as session:
        from open_workshop_manager.games.deletion import require_active_game

        await require_active_game(session, game_id, request)
        relation = await session.scalar(select(account.game_and_author.c.owner).where(
            account.game_and_author.c.game_id == game_id,
            account.game_and_author.c.user_id == author_id,
        ))
        if relation is True:
            raise standarts.ConflictError(detail="Transfer ownership before removing the owner.", code="GAME_OWNER_REQUIRED", instance=str(request.url))
        if relation is not None:
            await session.execute(delete(account.game_and_author).where(
                account.game_and_author.c.game_id == game_id,
                account.game_and_author.c.user_id == author_id,
            ))
            await session.commit()
    return Response(status_code=204)


def _raise_not_found(request: Request, code: str, detail: str) -> None:
    raise standarts.StandardAPIError(
        status_code=404,
        title="Not Found",
        detail=detail,
        code=code,
        instance=str(request.url),
    )


def _raise_conflict(request: Request, code: str, detail: str) -> None:
    raise standarts.StandardAPIError(
        status_code=409,
        title="Conflict",
        detail=detail,
        code=code,
        instance=str(request.url),
    )


async def _ensure_game_exists(session: AsyncSession, request: Request, game_id: int) -> None:
    game = await session.get(catalog.Game, game_id)
    if game is None:
        _raise_not_found(request, "GAME_NOT_FOUND", "Game not found.")


async def _ensure_genre_exists(session: AsyncSession, request: Request, genre_id: int) -> None:
    genre = await session.get(catalog.Genre, genre_id)
    if genre is None:
        _raise_not_found(request, "GENRE_NOT_FOUND", "Genre not found.")


async def _ensure_tag_exists(session: AsyncSession, request: Request, tag_id: int) -> None:
    tag = await session.get(catalog.Tag, tag_id)
    if tag is None:
        _raise_not_found(request, "TAG_NOT_FOUND", "Tag not found.")


async def _ensure_mod_exists(session: AsyncSession, request: Request, mod_id: int) -> None:
    mod = await session.get(catalog.Mod, mod_id)
    if mod is None:
        _raise_not_found(request, "MOD_NOT_FOUND", "Mod not found.")


async def _associate(
    request: Request,
    *,
    table,
    insert_values: dict[str, object],
    exists_where,
    delete_where,
    conflict_code: str,
    conflict_detail: str,
) -> None:
    async with catalog.AsyncSessionLocal() as session:
        exists = await session.execute(select(table).where(*exists_where))
        if exists.first() is not None:
            _raise_conflict(request, conflict_code, conflict_detail)
        await session.execute(insert(table).values(**insert_values))
        await session.commit()


async def _delete_assoc(request: Request, *, table, delete_where) -> None:
    async with catalog.AsyncSessionLocal() as session:
        await session.execute(delete(table).where(*delete_where))
        await session.commit()


@router.post(
    "/games/{game_id}/genres/{genre_id}",
    tags=["Association", "Game", "Genre"],
    summary="Add game genre",
    description="Associates a genre with a game.",
    status_code=204,
)
async def add_game_genre(request: Request, game_id: int, genre_id: int):
    access_result = await tools.access_game_action(request=request, game_id=game_id)
    tools.require_access_right(request, access_result, access_result.edit.genres)

    async with catalog.AsyncSessionLocal() as session:
        await _ensure_game_exists(session, request, game_id)
        await _ensure_genre_exists(session, request, genre_id)
        exists = await session.execute(
            select(catalog.game_genres).where(
                catalog.game_genres.c.game_id == game_id,
                catalog.game_genres.c.genre_id == genre_id,
            )
        )
        if exists.first() is not None:
            _raise_conflict(request, "ASSOCIATION_ALREADY_EXISTS", "The association is already present.")
        await session.execute(
            insert(catalog.game_genres).values(game_id=game_id, genre_id=genre_id)
        )
        await session.commit()

    return Response(status_code=204)


@router.delete(
    "/games/{game_id}/genres/{genre_id}",
    tags=["Association", "Game", "Genre"],
    summary="Remove game genre",
    description="Removes a genre association from a game.",
    status_code=204,
)
async def delete_game_genre(request: Request, game_id: int, genre_id: int):
    access_result = await tools.access_game_action(request=request, game_id=game_id)
    tools.require_access_right(request, access_result, access_result.edit.genres)

    async with catalog.AsyncSessionLocal() as session:
        await _ensure_game_exists(session, request, game_id)
        await _ensure_genre_exists(session, request, genre_id)
        await session.execute(
            delete(catalog.game_genres).where(
                catalog.game_genres.c.game_id == game_id,
                catalog.game_genres.c.genre_id == genre_id,
            )
        )
        await session.commit()

    return Response(status_code=204)


@router.post(
    "/games/{game_id}/tags/{tag_id}",
    tags=["Association", "Game", "Tag"],
    summary="Allow game tag",
    description="Allows a tag for a game.",
    status_code=204,
)
async def add_game_tag(request: Request, game_id: int, tag_id: int):
    access_result = await tools.access_game_action(request=request, game_id=game_id)
    tools.require_access_right(request, access_result, access_result.edit.tags)

    async with catalog.AsyncSessionLocal() as session:
        await _ensure_game_exists(session, request, game_id)
        await _ensure_tag_exists(session, request, tag_id)
        tag_game = await session.scalar(select(catalog.Tag.game_id).where(catalog.Tag.id == tag_id))
        if tag_game != game_id:
            raise standarts.ConflictError(detail="Tag belongs to another game.", code="TAG_GAME_MISMATCH", instance=str(request.url))
        exists = await session.execute(
            select(catalog.allowed_mods_tags).where(
                catalog.allowed_mods_tags.c.game_id == game_id,
                catalog.allowed_mods_tags.c.tag_id == tag_id,
            )
        )
        if exists.first() is not None:
            _raise_conflict(request, "ASSOCIATION_ALREADY_EXISTS", "The association is already present.")
        await session.execute(
            insert(catalog.allowed_mods_tags).values(game_id=game_id, tag_id=tag_id)
        )
        await session.commit()

    return Response(status_code=204)


@router.delete(
    "/games/{game_id}/tags/{tag_id}",
    tags=["Association", "Game", "Tag"],
    summary="Disallow game tag",
    description="Removes a tag allowance from a game.",
    status_code=204,
)
async def delete_game_tag(request: Request, game_id: int, tag_id: int):
    access_result = await tools.access_game_action(request=request, game_id=game_id)
    tools.require_access_right(request, access_result, access_result.edit.tags)

    async with catalog.AsyncSessionLocal() as session:
        await _ensure_game_exists(session, request, game_id)
        await _ensure_tag_exists(session, request, tag_id)
        await session.execute(
            delete(catalog.allowed_mods_tags).where(
                catalog.allowed_mods_tags.c.game_id == game_id,
                catalog.allowed_mods_tags.c.tag_id == tag_id,
            )
        )
        await session.commit()

    return Response(status_code=204)


@router.post(
    "/mods/{mod_id}/dependencies/{dependency_mod_id}",
    tags=["Association", "Mod"],
    summary="Add mod dependency",
    description="Adds a dependency between two mods. Optional dependencies can be updated with PUT on the same resource.",
    status_code=204,
)
@router.put(
    "/mods/{mod_id}/dependencies/{dependency_mod_id}",
    tags=["Association", "Mod"],
    summary="Update mod dependency",
    description="Creates or updates a dependency between two mods and stores whether it is optional.",
    status_code=204,
)
async def upsert_mod_dependency(
    request: Request,
    mod_id: int,
    dependency_mod_id: int,
    payload: ModDependencyUpsert | None = None,
):
    await tools.access_mods(request=request, mods_ids=[mod_id], edit=True)
    optional = bool(payload.optional) if payload is not None else False

    async with catalog.AsyncSessionLocal() as session:
        await _ensure_mod_exists(session, request, mod_id)
        await _ensure_mod_exists(session, request, dependency_mod_id)
        exists = await session.execute(
            select(catalog.mods_dependencies.c.optional).where(
                catalog.mods_dependencies.c.mod_id == mod_id,
                catalog.mods_dependencies.c.dependence == dependency_mod_id,
            )
        )
        existing_row = exists.first()
        if existing_row is not None:
            if request.method == "POST":
                _raise_conflict(request, "ASSOCIATION_ALREADY_EXISTS", "The association is already present.")
            current_optional = bool(
                getattr(
                    existing_row,
                    "optional",
                    existing_row[0] if hasattr(existing_row, "__getitem__") else existing_row,
                )
            )
            if current_optional != optional:
                await session.execute(
                    update(catalog.mods_dependencies)
                    .where(
                        catalog.mods_dependencies.c.mod_id == mod_id,
                        catalog.mods_dependencies.c.dependence == dependency_mod_id,
                    )
                    .values(optional=optional)
                )
            await session.commit()
            return Response(status_code=204)

        await session.execute(
            insert(catalog.mods_dependencies).values(
                mod_id=mod_id,
                dependence=dependency_mod_id,
                optional=optional,
            )
        )
        await session.commit()

    return Response(status_code=204)


@router.delete(
    "/mods/{mod_id}/dependencies/{dependency_mod_id}",
    tags=["Association", "Mod"],
    summary="Remove mod dependency",
    description="Removes a dependency between two mods.",
    status_code=204,
)
async def delete_mod_dependency(request: Request, mod_id: int, dependency_mod_id: int):
    await tools.access_mods(request=request, mods_ids=[mod_id], edit=True)

    async with catalog.AsyncSessionLocal() as session:
        await _ensure_mod_exists(session, request, mod_id)
        await _ensure_mod_exists(session, request, dependency_mod_id)
        await session.execute(
            delete(catalog.mods_dependencies).where(
                catalog.mods_dependencies.c.mod_id == mod_id,
                catalog.mods_dependencies.c.dependence == dependency_mod_id,
            )
        )
        await session.commit()

    return Response(status_code=204)


@router.post(
    "/mods/{mod_id}/conflicts/{conflict_mod_id}",
    tags=["Association", "Mod"],
    summary="Add mod conflict",
    description="Adds a conflicting relation between two mods.",
    status_code=204,
)
@router.put(
    "/mods/{mod_id}/conflicts/{conflict_mod_id}",
    tags=["Association", "Mod"],
    summary="Update mod conflict",
    description="Creates a conflicting relation between two mods and keeps the operation idempotent.",
    status_code=204,
)
async def upsert_mod_conflict(request: Request, mod_id: int, conflict_mod_id: int):
    await tools.access_mods(request=request, mods_ids=[mod_id], edit=True)

    async with catalog.AsyncSessionLocal() as session:
        await _ensure_mod_exists(session, request, mod_id)
        await _ensure_mod_exists(session, request, conflict_mod_id)
        exists = await session.execute(
            select(catalog.mods_conflicts.c.conflict).where(
                catalog.mods_conflicts.c.mod_id == mod_id,
                catalog.mods_conflicts.c.conflict == conflict_mod_id,
            )
        )
        if exists.first() is not None:
            if request.method == "POST":
                _raise_conflict(request, "ASSOCIATION_ALREADY_EXISTS", "The association is already present.")
            return Response(status_code=204)

        await session.execute(
            insert(catalog.mods_conflicts).values(
                mod_id=mod_id,
                conflict=conflict_mod_id,
            )
        )
        await session.commit()

    return Response(status_code=204)


@router.delete(
    "/mods/{mod_id}/conflicts/{conflict_mod_id}",
    tags=["Association", "Mod"],
    summary="Remove mod conflict",
    description="Removes a conflicting relation between two mods.",
    status_code=204,
)
async def delete_mod_conflict(request: Request, mod_id: int, conflict_mod_id: int):
    await tools.access_mods(request=request, mods_ids=[mod_id], edit=True)

    async with catalog.AsyncSessionLocal() as session:
        await _ensure_mod_exists(session, request, mod_id)
        await _ensure_mod_exists(session, request, conflict_mod_id)
        await session.execute(
            delete(catalog.mods_conflicts).where(
                catalog.mods_conflicts.c.mod_id == mod_id,
                catalog.mods_conflicts.c.conflict == conflict_mod_id,
            )
        )
        await session.commit()

    return Response(status_code=204)


@router.post(
    "/mods/{mod_id}/tags/{tag_id}",
    tags=["Association", "Mod", "Tag"],
    summary="Add mod tag",
    description="Associates a tag with a mod.",
    status_code=204,
)
async def add_mod_tag(request: Request, mod_id: int, tag_id: int):
    await tools.access_mods(request=request, mods_ids=[mod_id], edit=True)

    async with catalog.AsyncSessionLocal() as session:
        mod = await session.get(catalog.Mod, mod_id, with_for_update=True)
        if mod is None:
            _raise_not_found(request, "MOD_NOT_FOUND", "Mod not found.")
        await _ensure_tag_exists(session, request, tag_id)
        tag_game = await session.scalar(select(catalog.Tag.game_id).where(catalog.Tag.id == tag_id))
        if tag_game != mod.game:
            raise standarts.ConflictError(detail="Tag belongs to another game.", code="TAG_GAME_MISMATCH", instance=str(request.url))
        exists = await session.execute(
            select(catalog.mods_tags).where(
                catalog.mods_tags.c.mod_id == mod_id,
                catalog.mods_tags.c.tag_id == tag_id,
            )
        )
        if exists.first() is not None:
            _raise_conflict(request, "ASSOCIATION_ALREADY_EXISTS", "The association is already present.")
        await session.execute(
            insert(catalog.mods_tags).values(mod_id=mod_id, tag_id=tag_id)
        )
        await session.commit()

    return Response(status_code=204)


@router.delete(
    "/mods/{mod_id}/tags/{tag_id}",
    tags=["Association", "Mod", "Tag"],
    summary="Remove mod tag",
    description="Removes a tag association from a mod.",
    status_code=204,
)
async def delete_mod_tag(request: Request, mod_id: int, tag_id: int):
    await tools.access_mods(request=request, mods_ids=[mod_id], edit=True)

    async with catalog.AsyncSessionLocal() as session:
        await _ensure_mod_exists(session, request, mod_id)
        await _ensure_tag_exists(session, request, tag_id)
        await session.execute(
            delete(catalog.mods_tags).where(
                catalog.mods_tags.c.mod_id == mod_id,
                catalog.mods_tags.c.tag_id == tag_id,
            )
        )
        await session.commit()

    return Response(status_code=204)


@router.put(
    "/mods/{mod_id}/authors/{author_id}",
    tags=["Association", "Mod", "Author"],
    summary="Set mod author",
    description="Creates or updates a mod author assignment. When owner is true, this author becomes the owner and other authors are demoted.",
    status_code=204,
)
async def put_mod_author(request: Request, mod_id: int, author_id: int, payload: ModAuthorUpsert):
    access = await tools.access_mod_action(request=request, mod_id=mod_id, author_id=author_id, mode=payload.owner)
    tools.require_access_right(request, access, access.edit.authors)
    async with account.AsyncSessionLocal() as session:
        if await session.get(catalog.Mod, mod_id, with_for_update=True) is None:
            _raise_not_found(request, "MOD_NOT_FOUND", "Mod not found.")
        user = await session.get(account.Account, author_id)
        if user is None:
            raise standarts.NotFoundError(detail="User not found", instance=str(request.url))

        relation_owner = await session.scalar(
            select(account.mod_and_author.c.owner).where(
                account.mod_and_author.c.mod_id == mod_id,
                account.mod_and_author.c.user_id == author_id,
            )
        )

        if payload.owner:
            await session.execute(
                update(account.mod_and_author)
                .where(account.mod_and_author.c.mod_id == mod_id)
                .where(account.mod_and_author.c.user_id != author_id)
                .values(owner=False)
            )

        if relation_owner is None:
            await session.execute(
                insert(account.mod_and_author).values(
                    mod_id=mod_id,
                    user_id=author_id,
                    owner=bool(payload.owner),
                )
            )
            await session.execute(
                update(account.Account)
                .where(account.Account.id == author_id)
                .values(author_mods=func.coalesce(account.Account.author_mods, 0) + 1)
            )
        else:
            await session.execute(
                update(account.mod_and_author)
                .where(account.mod_and_author.c.mod_id == mod_id)
                .where(account.mod_and_author.c.user_id == author_id)
                .values(owner=bool(payload.owner))
            )

        await session.commit()

    return Response(status_code=204)


@router.delete(
    "/mods/{mod_id}/authors/{author_id}",
    tags=["Association", "Mod", "Author"],
    summary="Remove mod author",
    description="Removes a mod author assignment.",
    status_code=204,
)
async def delete_mod_author(request: Request, mod_id: int, author_id: int):
    access = await tools.access_mod_action(request=request, mod_id=mod_id, author_id=author_id, mode=False)
    tools.require_access_right(request, access, access.edit.authors)
    async with account.AsyncSessionLocal() as session:
        if await session.get(catalog.Mod, mod_id, with_for_update=True) is None:
            _raise_not_found(request, "MOD_NOT_FOUND", "Mod not found.")
        user = await session.get(account.Account, author_id)
        if user is None:
            raise standarts.NotFoundError(detail="User not found", instance=str(request.url))

        relation_owner = await session.scalar(
            select(account.mod_and_author.c.owner).where(
                account.mod_and_author.c.mod_id == mod_id,
                account.mod_and_author.c.user_id == author_id,
            )
        )

        if relation_owner is not None:
            await session.execute(
                delete(account.mod_and_author).where(
                    account.mod_and_author.c.mod_id == mod_id,
                    account.mod_and_author.c.user_id == author_id,
                )
            )
            await session.execute(
                update(account.Account)
                .where(account.Account.id == author_id)
                .values(author_mods=func.coalesce(account.Account.author_mods, 0) - 1)
            )

        await session.commit()

    return Response(status_code=204)
