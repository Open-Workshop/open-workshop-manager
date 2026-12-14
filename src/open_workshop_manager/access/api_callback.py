from __future__ import annotations

import datetime
from typing import Any

from fastapi import APIRouter, Cookie, Header, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from open_workshop_manager import permissions, standarts, tools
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
    game_permissions: str = ""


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
    mute_until: datetime.datetime | None = None
    permissions: str = ""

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
    permissions_value: str = "",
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
        mute_until=row.mute_until,
        permissions=permissions_value,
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
        moderation_set = aliased(account.RightsSet)
        stmt = (
            select(*columns, account.mod_and_author.c.owner,
                   account.game_mod_moderators.c.user_id.label("moderator_user_id"),
                   account.game_mod_moderators.c.permissions_override.label("game_override"),
                   moderation_set.permissions.label("game_base"))
            .select_from(catalog.Mod)
            .outerjoin(
                account.mod_and_author,
                and_(
                    account.mod_and_author.c.mod_id == catalog.Mod.id,
                    account.mod_and_author.c.user_id == owner_id,
                ),
            )
            .outerjoin(
                account.game_mod_moderators,
                and_(account.game_mod_moderators.c.game_id == catalog.Mod.game,
                     account.game_mod_moderators.c.user_id == owner_id),
            )
            .outerjoin(moderation_set, moderation_set.id == account.game_mod_moderators.c.rights_set_id)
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
        game_permissions = ""
        if getattr(row, "moderator_user_id", None) is not None:
            if row.game_base is None:
                raise RuntimeError("The game moderation rights set is missing")
            game_permissions = permissions.combine_rules(row.game_base, row.game_override)
        output.append(
            AccessModEntry(
                mod_id=mod_id,
                public=int(getattr(row, "public", 0) or 0),
                condition=int(getattr(row, "condition", 0) or 0),
                owner=bool(relation is True),
                member=bool(relation is False),
                game_permissions=game_permissions,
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
            default_set_id = select(account.RightsSet.id).where(
                account.RightsSet.default_marker == "default"
            ).scalar_subquery()
            result = await session.execute(
                select(account.Session, account.Account, account.RightsSet)
                .join(account.Account, account.Account.id == account.Session.owner_id)
                .outerjoin(account.RightsSet, account.RightsSet.id == func.coalesce(account.Account.rights_set_id, default_set_id))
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
                session_row, account_row, rights_set = row
                if rights_set is None:
                    raise RuntimeError("The configured rights set is missing")
                session_owner_id = account_row.id
                session_context = _context_from_account(
                    account_row,
                    authenticated=True,
                    login_method=session_row.login_method,
                    permissions_value=permissions.combine_permissions(rights_set, account_row.permissions_override),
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
