from __future__ import annotations

import datetime
from typing import Any

from fastapi import APIRouter, Cookie, Header, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from open_workshop_manager import standarts, tools
from open_workshop_manager.sql_logic import sql_account as account
from open_workshop_manager.sql_logic import sql_catalog as catalog

router = APIRouter()


class AccessGameEntry(BaseModel):
    game_id: int
    condition: int = 0
    owner: bool = False
    member: bool = False


class AccessModEntry(BaseModel):
    model_config = ConfigDict(from_attributes=True, extra="ignore")

    mod_id: int
    public: int = 0
    condition: int = 0
    owner: bool = False
    member: bool = False


class AccessModpackEntry(BaseModel):
    model_config = ConfigDict(from_attributes=True, extra="ignore")

    modpack_id: int
    public: int = 0
    condition: int = 0
    owner: bool = False
    member: bool = False

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)


class AccessCallbackRequest(BaseModel):
    model_config = ConfigDict(from_attributes=True, extra="ignore")

    games_ids: list[int] = Field(default_factory=list)
    mods_ids: list[int] = Field(default_factory=list)
    modpacks_ids: list[int] = Field(default_factory=list)


class AccessCallbackContext(BaseModel):
    model_config = ConfigDict(from_attributes=True, extra="ignore")

    authenticated: bool = False
    owner_id: int = -1
    login_method: str | None = None

    admin: bool = False
    write_comments: bool = False
    set_reactions: bool = False
    create_reactions: bool = False
    mute_until: datetime.datetime | None = None
    mute_users: bool = False

    publish_games: bool = False
    change_self_games: bool = False
    change_games: bool = False
    change_authorship_games: bool = False
    delete_games: bool = False

    publish_mods: bool = False
    change_authorship_mods: bool = False
    change_self_mods: bool = False
    change_mods: bool = False
    delete_self_mods: bool = False
    delete_mods: bool = False

    publish_modpacks: bool = False
    change_authorship_modpacks: bool = False
    change_self_modpacks: bool = False
    change_modpacks: bool = False
    delete_self_modpacks: bool = False
    delete_modpacks: bool = False

    create_forums: bool = False
    change_authorship_forums: bool = False
    change_self_forums: bool = False
    change_forums: bool = False
    delete_self_forums: bool = False
    delete_forums: bool = False

    change_username: bool = False
    change_about: bool = False
    change_avatar: bool = False
    vote_for_reputation: bool = False

    last_username_reset: datetime.datetime | None = None
    last_password_reset: datetime.datetime | None = None
    password_change_available_at: datetime.datetime | None = None
    username_change_available_at: datetime.datetime | None = None

    games: list[AccessGameEntry] | None = None
    mods: list[AccessModEntry] | None = None
    modpacks: list[AccessModpackEntry] | None = None

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)


def _bearer_token(authorization: str) -> str:
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer":
        return ""
    return token.strip()


def _context_from_account(
    row: account.Account | None,
    *,
    authenticated: bool,
    login_method: str | None = None,
) -> AccessCallbackContext:
    if row is None:
        return AccessCallbackContext(
            authenticated=authenticated,
            owner_id=-1,
            login_method=login_method,
        )

    password_change_available_at = (
        row.last_password_reset + datetime.timedelta(minutes=5)
        if row.last_password_reset
        else None
    )
    username_change_available_at = (
        row.last_username_reset + datetime.timedelta(days=30)
        if row.last_username_reset
        else None
    )
    return AccessCallbackContext(
        authenticated=authenticated,
        owner_id=row.id,
        login_method=login_method,
        admin=bool(row.admin),
        write_comments=bool(row.write_comments),
        set_reactions=bool(row.set_reactions),
        create_reactions=bool(row.create_reactions),
        mute_until=row.mute_until,
        mute_users=bool(row.mute_users),
        publish_games=bool(row.publish_games),
        change_self_games=bool(row.change_self_games),
        change_games=bool(row.change_games),
        change_authorship_games=bool(row.change_authorship_games),
        delete_games=bool(row.delete_games),
        publish_mods=bool(row.publish_mods),
        change_authorship_mods=bool(row.change_authorship_mods),
        change_self_mods=bool(row.change_self_mods),
        change_mods=bool(row.change_mods),
        delete_self_mods=bool(row.delete_self_mods),
        delete_mods=bool(row.delete_mods),
        publish_modpacks=bool(row.publish_modpacks),
        change_authorship_modpacks=bool(row.change_authorship_modpacks),
        change_self_modpacks=bool(row.change_self_modpacks),
        change_modpacks=bool(row.change_modpacks),
        delete_self_modpacks=bool(row.delete_self_modpacks),
        delete_modpacks=bool(row.delete_modpacks),
        create_forums=bool(row.create_forums),
        change_authorship_forums=bool(row.change_authorship_forums),
        change_self_forums=bool(row.change_self_forums),
        change_forums=bool(row.change_forums),
        delete_self_forums=bool(row.delete_self_forums),
        delete_forums=bool(row.delete_forums),
        change_username=bool(row.change_username),
        change_about=bool(row.change_about),
        change_avatar=bool(row.change_avatar),
        vote_for_reputation=bool(row.vote_for_reputation),
        last_username_reset=row.last_username_reset,
        last_password_reset=row.last_password_reset,
        password_change_available_at=password_change_available_at,
        username_change_available_at=username_change_available_at,
    )


async def _load_games(session: AsyncSession, owner_id: int, game_ids: list[int]) -> list[AccessGameEntry]:
    ids = list(dict.fromkeys(int(game_id) for game_id in game_ids if int(game_id) > 0))
    if not ids:
        return []
    stmt = (
        select(catalog.Game.id, catalog.Game.condition, account.game_and_author.c.owner)
        .select_from(catalog.Game)
        .outerjoin(
            account.game_and_author,
            and_(account.game_and_author.c.game_id == catalog.Game.id,
                 account.game_and_author.c.user_id == owner_id),
        )
        .where(catalog.Game.id.in_(ids))
    )
    rows = (await session.execute(stmt)).all()
    return [AccessGameEntry(game_id=row.id, condition=row.condition or 0,
                            owner=row.owner is True, member=row.owner is False) for row in rows]


async def _load_mods(
    session: AsyncSession,
    owner_id: int,
    mod_ids: list[int],
) -> list[AccessModEntry]:
    if not mod_ids:
        return []

    unique_ids = list(dict.fromkeys(int(mod_id) for mod_id in mod_ids if int(mod_id) > 0))
    if not unique_ids:
        return []

    columns = (
        catalog.Mod.id.label("mod_id"),
        catalog.Mod.public,
        catalog.Mod.condition,
    )
    if owner_id > 0:
        stmt = (
            select(*columns, account.mod_and_author.c.owner)
            .select_from(catalog.Mod)
            .outerjoin(
                account.mod_and_author,
                and_(
                    account.mod_and_author.c.mod_id == catalog.Mod.id,
                    account.mod_and_author.c.user_id == owner_id,
                ),
            )
            .where(catalog.Mod.id.in_(unique_ids))
        )
    else:
        stmt = select(*columns).where(catalog.Mod.id.in_(unique_ids))

    result = await session.execute(stmt)
    mod_rows = {int(row.mod_id): row for row in result.all()}

    output: list[AccessModEntry] = []
    for mod_id in unique_ids:
        row = mod_rows.get(mod_id)
        if row is None:
            continue
        relation = getattr(row, "owner", None)
        output.append(
            AccessModEntry(
                mod_id=mod_id,
                public=int(getattr(row, "public", 0) or 0),
                condition=int(getattr(row, "condition", 0) or 0),
                owner=bool(relation is True),
                member=bool(relation is False),
            )
        )
    return output


async def _load_modpacks(
    session: AsyncSession,
    owner_id: int,
    modpack_ids: list[int],
) -> list[AccessModpackEntry]:
    if not modpack_ids:
        return []

    unique_ids = list(dict.fromkeys(int(modpack_id) for modpack_id in modpack_ids if int(modpack_id) > 0))
    if not unique_ids:
        return []

    columns = (
        catalog.Modpack.id.label("modpack_id"),
        catalog.Modpack.public,
        catalog.Modpack.condition,
    )
    if owner_id > 0:
        stmt = (
            select(*columns, account.modpack_and_author.c.owner)
            .select_from(catalog.Modpack)
            .outerjoin(
                account.modpack_and_author,
                and_(
                    account.modpack_and_author.c.modpack_id == catalog.Modpack.id,
                    account.modpack_and_author.c.user_id == owner_id,
                ),
            )
            .where(catalog.Modpack.id.in_(unique_ids))
        )
    else:
        stmt = select(*columns).where(catalog.Modpack.id.in_(unique_ids))

    result = await session.execute(stmt)
    modpack_rows = {int(row.modpack_id): row for row in result.all()}

    output: list[AccessModpackEntry] = []
    for modpack_id in unique_ids:
        row = modpack_rows.get(modpack_id)
        if row is None:
            continue
        relation = getattr(row, "owner", None)
        output.append(
            AccessModpackEntry(
                modpack_id=modpack_id,
                public=int(getattr(row, "public", 0) or 0),
                condition=int(getattr(row, "condition", 0) or 0),
                owner=bool(relation is True),
                member=bool(relation is False),
            )
        )
    return output


@router.post(
    "/internal/access/context",
    tags=["Access"],
    summary="Trusted static access context",
    include_in_schema=False,
    response_model=AccessCallbackContext,
    response_model_exclude_none=True,
)
async def callback_context(
    request: Request,
    payload: AccessCallbackRequest | None = None,
    access_token: str | None = Cookie(None, alias="accessToken"),
    authorization: str = Header("", alias="Authorization"),
):
    """Returns a trusted static access context for internal services."""

    if not await tools.check_token(
        "ACCESS_CALLBACK_TOKEN", _bearer_token(authorization)
    ):
        raise standarts.ForbiddenError(instance=str(request.url))

    games_ids = list(payload.games_ids) if payload is not None else []
    mods_ids = list(payload.mods_ids) if payload is not None else []
    modpacks_ids = list(payload.modpacks_ids) if payload is not None else []
    if not access_token and not games_ids and not mods_ids and not modpacks_ids:
        return AccessCallbackContext(authenticated=False, owner_id=-1)

    session_context = AccessCallbackContext(authenticated=False)
    session_owner_id = -1

    async with account.AsyncSessionLocal() as session:
        session_row = None
        account_row = None
        if access_token:
            now = datetime.datetime.now()
            result = await session.execute(
                select(account.Session, account.Account)
                .join(account.Account, account.Account.id == account.Session.owner_id)
                .where(
                    account.Session.access_token == account.hash_session_token(access_token),
                    account.Session.broken.is_(None),
                    account.Session.end_date_access > now,
                    account.Session.end_date_refresh > now,
                    account.Account.username.is_not(None),
                    account.Account.username != "",
                )
            )
            row = result.first()
            if row is not None:
                session_row, account_row = row
                session_owner_id = account_row.id
                session_context = _context_from_account(
                    account_row,
                    authenticated=True,
                    login_method=session_row.login_method,
                )
                now = datetime.datetime.now()
                if account.should_touch_session(session_row.last_request_date, now):
                    session_row.last_request_date = now
                    await session.commit()

        if account_row is None and session_owner_id < 0:
            session_context = AccessCallbackContext(authenticated=False, owner_id=-1)

        session_context.games = await _load_games(session, session_owner_id, games_ids) if games_ids else None
        session_context.mods = (
            await _load_mods(session, session_owner_id, mods_ids) if mods_ids else None
        )
        session_context.modpacks = (
            await _load_modpacks(session, session_owner_id, modpacks_ids)
            if modpacks_ids
            else None
        )
    return session_context
