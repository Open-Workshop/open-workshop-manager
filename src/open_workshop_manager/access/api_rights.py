"""Administrative management of reusable named permission sets."""

from __future__ import annotations

from fastapi import APIRouter, Query, Request
from pydantic import Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from open_workshop_manager import permissions, standarts, tools
from open_workshop_manager.api_helpers import make_list_response
from open_workshop_manager.api_models import ApiModel, ListResponse, PermissionChanges, ReadModel
from open_workshop_manager.sql_logic import sql_account as account

router = APIRouter()


class RightsSetRead(ReadModel):
    id: int
    name: str
    permissions: str
    is_default: bool


class RightsSetCreate(ApiModel):
    name: str = Field(min_length=1, max_length=128)
    permissions: str


class RightsSetPatch(ApiModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    permissions: PermissionChanges | None = None


class PermissionDefinitionCreate(ApiModel):
    code: str = Field(min_length=3, max_length=128)


class PermissionDefinitionRead(ReadModel):
    code: str


def _read(row: account.RightsSet) -> RightsSetRead:
    return RightsSetRead(
        id=row.id,
        name=row.name,
        permissions=row.permissions,
        is_default=row.default_marker == "default",
    )


async def _validated(session, value: str, request: Request) -> str:
    try:
        return await permissions.validate_rules(session, value)
    except ValueError as exc:
        raise standarts.BadRequestError(
            detail=str(exc), instance=str(request.url)
        ) from exc


@router.get(
    "/rights-sets",
    tags=["Rights"],
    summary="List permission sets",
    description="Lists reusable permission sets. Requires an administrator.",
    response_model=ListResponse[RightsSetRead],
)
async def list_rights_sets(
    request: Request,
    page: int = Query(0, ge=0),
    page_size: int = Query(50, ge=1, le=100),
):
    await tools.access_admin(request)
    async with account.AsyncSessionLocal() as session:
        total = await session.scalar(
            select(func.count()).select_from(account.RightsSet)
        )
        rows = (
            await session.scalars(
                select(account.RightsSet)
                .order_by(account.RightsSet.id)
                .offset(page * page_size)
                .limit(page_size)
            )
        ).all()
        return make_list_response(
            [_read(row).model_dump() for row in rows],
            page=page,
            page_size=page_size,
            total=total or 0,
        )


@router.get(
    "/permission-definitions",
    tags=["Rights"],
    summary="List permission codes",
    description="Lists the configured permission codes. Requires an administrator.",
    response_model=ListResponse[PermissionDefinitionRead],
)
async def list_permission_definitions(
    request: Request,
    page: int = Query(0, ge=0),
    page_size: int = Query(50, ge=1, le=100),
):
    await tools.access_admin(request)
    async with account.AsyncSessionLocal() as session:
        total = await session.scalar(
            select(func.count()).select_from(account.PermissionDefinition)
        )
        rows = (
            await session.scalars(
                select(account.PermissionDefinition.code)
                .order_by(account.PermissionDefinition.code)
                .offset(page * page_size)
                .limit(page_size)
            )
        ).all()
        return make_list_response(
            [{"code": code} for code in rows],
            page=page,
            page_size=page_size,
            total=total or 0,
        )


@router.post(
    "/permission-definitions",
    tags=["Rights"],
    summary="Register a permission code",
    description="Registers an entity and action code. Enforcement still requires a corresponding Access check.",
    status_code=201,
    response_model=PermissionDefinitionRead,
)
async def create_permission_definition(
    request: Request, payload: PermissionDefinitionCreate
) -> dict[str, str]:
    await tools.access_admin(request)
    try:
        permissions.parse_rules(f"{payload.code}=1")
    except ValueError as exc:
        raise standarts.BadRequestError(
            detail=str(exc), instance=str(request.url)
        ) from exc
    async with account.AsyncSessionLocal() as session:
        session.add(account.PermissionDefinition(code=payload.code))
        try:
            await session.commit()
        except IntegrityError as exc:
            raise standarts.ConflictError(
                detail="Permission code already exists.", instance=str(request.url)
            ) from exc
    return {"code": payload.code}


@router.post(
    "/rights-sets",
    tags=["Rights"],
    summary="Create permission set",
    description="Creates a reusable permission set. Requires an administrator.",
    status_code=201,
    response_model=RightsSetRead,
)
async def create_rights_set(
    request: Request, payload: RightsSetCreate
) -> RightsSetRead:
    await tools.access_admin(request)
    async with account.AsyncSessionLocal() as session:
        row = account.RightsSet(
            name=payload.name,
            permissions=await _validated(session, payload.permissions, request),
        )
        session.add(row)
        try:
            await session.commit()
        except IntegrityError as exc:
            raise standarts.ConflictError(
                detail="Rights set name already exists.", instance=str(request.url)
            ) from exc
        return _read(row)


@router.patch(
    "/rights-sets/{set_id}",
    tags=["Rights"],
    summary="Update permission set",
    description="Updates a reusable permission set. Changes apply to accounts using it, subject to their overrides.",
    response_model=RightsSetRead,
)
async def patch_rights_set(
    request: Request, set_id: int, payload: RightsSetPatch
) -> RightsSetRead:
    await tools.access_admin(request)
    data = payload.model_dump(exclude_unset=True)
    if not data or any(value is None for value in data.values()):
        raise standarts.BadRequestError(
            detail="Provide non-null fields to update.", instance=str(request.url)
        )
    async with account.AsyncSessionLocal() as session:
        row = await session.get(account.RightsSet, set_id, with_for_update=True)
        if row is None:
            raise standarts.NotFoundError(
                detail="Rights set not found.", instance=str(request.url)
            )
        if "permissions" in data:
            try:
                data["permissions"] = await permissions.apply_changes(session, row.permissions, payload.permissions)
            except ValueError as exc:
                raise standarts.BadRequestError(detail=str(exc), instance=str(request.url)) from exc
        for key, value in data.items():
            setattr(row, key, value)
        try:
            await session.commit()
        except IntegrityError as exc:
            raise standarts.ConflictError(
                detail="Rights set name already exists.", instance=str(request.url)
            ) from exc
        return _read(row)
