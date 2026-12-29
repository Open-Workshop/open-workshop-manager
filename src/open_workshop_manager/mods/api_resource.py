"""Resource REST routes."""

from __future__ import annotations

from datetime import datetime
from typing import NoReturn

from fastapi import APIRouter, Query, Request, Response
from sqlalchemy import delete, func, select
from sqlalchemy.orm import load_only

from open_workshop_manager import standarts, tools
from open_workshop_manager.api_helpers import (
    ensure_fields_not_none,
    ensure_non_empty_patch,
    make_list_response,
    unique_ints,
)
from open_workshop_manager.api_models import (
    ResourceCreate,
    ResourceListResponse,
    ResourcePatch,
    ResourceRead,
)
from open_workshop_manager.limits import LIMITS
from open_workshop_manager.mods.file_deletion import lock_resource_owner
from open_workshop_manager.sql_logic import sql_catalog as catalog

router = APIRouter()

ALLOWED_OWNER_TYPES = {"mods", "games", "modpacks"}

RESOURCE_BAD_REQUEST_RESPONSE = standarts.response_spec(
    standarts.build_problem(
        400,
        title="Bad Request",
        detail="The resource request contains invalid owner data, URL, or sort order.",
        code="BAD_REQUEST",
    ),
    "Invalid request parameters.",
)

RESOURCE_NOT_FOUND_RESPONSE = standarts.response_spec(
    standarts.build_problem(
        404,
        title="Not Found",
        detail="Resource not found.",
        code="RESOURCE_NOT_FOUND",
    ),
    "Resource not found.",
)


def _raise_resource_not_found(request: Request) -> NoReturn:
    raise standarts.StandardAPIError(
        status_code=404,
        title="Not Found",
        detail="Resource not found.",
        code="RESOURCE_NOT_FOUND",
        instance=str(request.url),
    )


def _serialize_resource(resource: catalog.Resource) -> ResourceRead:
    real_url = getattr(resource, "real_url", getattr(resource, "url", ""))
    size_value = getattr(resource, "size", None)
    return ResourceRead(
        id=int(resource.id),
        owner_type=str(getattr(resource, "owner_type", "")),
        owner_id=int(getattr(resource, "owner_id", 0)),
        type=str(getattr(resource, "type", "")),
        sort_order=int(getattr(resource, "sort_order", 0) or 0),
        url=real_url,
        size=int(size_value) if size_value is not None else None,
        created_at=getattr(resource, "date_event", None),
        updated_at=getattr(resource, "date_event", None),
    )


def _ensure_owner_type(request: Request, owner_type: str) -> None:
    if owner_type not in ALLOWED_OWNER_TYPES:
        raise standarts.UnsupportedOwnerTypeError(instance=str(request.url))


async def _require_mod_access(request: Request, mod_id: int, *, edit: bool) -> None:
    await tools.access_mods(request=request, mods_ids=[mod_id], edit=edit)


async def _require_owner_access(request: Request, owner_type: str, owner_id: int, *, edit: bool) -> None:
    if owner_type == "mods":
        await _require_mod_access(request, owner_id, edit=edit)
        return
    if owner_type == "modpacks":
        await tools.access_modpacks(request=request, modpack_ids=[owner_id], edit=edit)
        return
    if owner_type == "games":
        access_result = await tools.access_game_action(request=request, game_id=owner_id)
        tools.require_access_right(request, access_result, access_result.edit.screenshots)
        return
    raise standarts.UnsupportedOwnerTypeError(instance=str(request.url))


@router.get(
    "/resources",
    tags=["Resource"],
    summary="List resources",
    description=(
        "Returns a paginated list of resources for one owner type.\n\n"
        "Use `sort=sort_order` or `sort=-sort_order` to control ordering.\n\n"
        "Use `only_urls=true` when the UI only needs the raw URLs."
    ),
    status_code=200,
    response_model=ResourceListResponse,
    response_model_exclude_none=True,
    response_description="Paginated resource list.",
    responses={400: RESOURCE_BAD_REQUEST_RESPONSE},
)
async def list_resources(
    request: Request,
    owner_type: str = Query(
        ...,
        max_length=LIMITS.resource.owner_type_max,
        description="Owner type to filter by (`mods`, `games`, or `modpacks`).",
    ),
    owner_id: int | None = Query(default=None, ge=1, description="Convenience filter for one owner ID."),
    owner_ids: list[int] = Query(default_factory=list, description="Owner IDs to include."),
    resource_ids: list[int] = Query(default_factory=list, description="Resource IDs to include."),
    types: list[str] = Query(default_factory=list, description="Resource types to include."),
    sort: str = Query(
        default="sort_order",
        description="Sort field, optionally prefixed with `-` for descending order. Only `sort_order` is supported.",
    ),
    only_urls: bool = Query(default=False, description="Return only resource URLs."),
    page_size: int = Query(
        LIMITS.page.default,
        ge=LIMITS.page.min,
        le=LIMITS.page.max,
        description="Maximum number of resources to return per page.",
    ),
    page: int = Query(0, ge=0, description="Zero-based page index."),
):
    _ensure_owner_type(request, owner_type)

    if owner_id is not None and not owner_ids:
        owner_ids = [owner_id]

    try:
        sort_clause = tools.sort_resources(sort)
    except KeyError as exc:
        raise standarts.StandardAPIError(
            status_code=400,
            title="Bad Request",
            detail="Unsupported sort field.",
            code="UNSUPPORTED_SORT_FIELD",
            instance=str(request.url),
            context={"field": exc.args[0] if exc.args else str(exc), "allowed": ["sort_order"]},
        ) from exc

    async with catalog.AsyncSessionLocal() as session:
        count_stmt = select(func.count()).select_from(catalog.Resource).where(
            catalog.Resource.owner_type == owner_type,
        )
        list_stmt = select(catalog.Resource).where(
            catalog.Resource.owner_type == owner_type,
        ).order_by(sort_clause, catalog.Resource.id.asc())

        if owner_ids:
            count_stmt = count_stmt.where(catalog.Resource.owner_id.in_(owner_ids))
            list_stmt = list_stmt.where(catalog.Resource.owner_id.in_(owner_ids))

        if resource_ids:
            count_stmt = count_stmt.where(catalog.Resource.id.in_(resource_ids))
            list_stmt = list_stmt.where(catalog.Resource.id.in_(resource_ids))

        if types:
            count_stmt = count_stmt.where(catalog.Resource.type.in_(types))
            list_stmt = list_stmt.where(catalog.Resource.type.in_(types))

        total = int((await session.scalar(count_stmt)) or 0)
        offset = page * page_size
        if only_urls:
            list_stmt = list_stmt.options(load_only(
                catalog.Resource.id, catalog.Resource.owner_id, catalog.Resource.url, raiseload=True
            ))
        rows = (await session.execute(list_stmt.offset(offset).limit(page_size))).scalars().all()

    if owner_type in {"mods", "modpacks"} and owner_ids and rows:
        owner_ids_to_check = unique_ints([int(row.owner_id) for row in rows])
        if owner_type == "mods":
            allowed_ids = await tools.access_mods(
                request=request,
                mods_ids=owner_ids_to_check,
                check_mode=True,
            )
        else:
            allowed_ids = await tools.access_modpacks(
                request=request,
                modpack_ids=owner_ids_to_check,
                check_mode=True,
            )
        if len(allowed_ids) != len(owner_ids_to_check):
            raise standarts.ForbiddenError(
                detail="Access denied.",
                instance=str(request.url),
                code="FORBIDDEN",
            )

    items: list[dict[str, object] | str] = []
    for row in rows:
        if only_urls:
            items.append(row.real_url)
        else:
            items.append(_serialize_resource(row).model_dump(mode="json", exclude_none=True))

    return make_list_response(items, page=page, page_size=page_size, total=total)


@router.get(
    "/resources/{resource_id}",
    tags=["Resource"],
    summary="Get resource",
    description="Returns a single resource by ID.",
    status_code=200,
    response_model=ResourceRead,
    response_model_exclude_none=True,
    response_description="Resource object.",
    responses={
        401: standarts.UNAUTHORIZED_RESPONSE_SPEC,
        403: standarts.FORBIDDEN_RESPONSE_SPEC,
        404: RESOURCE_NOT_FOUND_RESPONSE,
    },
)
async def get_resource(request: Request, resource_id: int) -> ResourceRead:
    async with catalog.AsyncSessionLocal() as session:
        resource = await session.get(catalog.Resource, resource_id)

    if resource is None:
        _raise_resource_not_found(request)

    if resource.owner_type == "mods":
        await tools.access_mods(request=request, mods_ids=[resource.owner_id])
    elif resource.owner_type == "modpacks":
        await tools.access_modpacks(request=request, modpack_ids=[resource.owner_id])

    return _serialize_resource(resource)


@router.post(
    "/resources",
    tags=["Resource"],
    summary="Create resource",
    description=(
        "Creates a new resource for a game, mod, or modpack owner.\n\n"
        "Set `sort_order` to control where the resource appears in list responses."
    ),
    status_code=201,
    response_model=ResourceRead,
    response_model_exclude_none=True,
    response_description="Created resource object.",
    responses={
        400: RESOURCE_BAD_REQUEST_RESPONSE,
        401: standarts.UNAUTHORIZED_RESPONSE_SPEC,
        403: standarts.FORBIDDEN_RESPONSE_SPEC,
    },
)
async def create_resource(
    response: Response,
    request: Request,
    payload: ResourceCreate,
) -> ResourceRead:
    _ensure_owner_type(request, payload.owner_type)
    await _require_owner_access(request, payload.owner_type, payload.owner_id, edit=True)

    if not payload.url.startswith("http"):
        raise standarts.PayloadTooLargeError(
            detail="Incorrect URL.",
            instance=str(request.url),
            code="RESOURCE_URL_INVALID",
            context={"field": "url"},
        )

    async with catalog.AsyncSessionLocal() as session:
        if payload.owner_type == "mods":
            await lock_resource_owner(session, payload.owner_id)
        if payload.owner_type == "games":
            from open_workshop_manager.games.deletion import require_active_game
            await require_active_game(session, payload.owner_id, request)
        resource = catalog.Resource(
            type=payload.type,
            sort_order=payload.sort_order,
            url=payload.url,
            size=None,
            date_event=datetime.now(),
            owner_type=payload.owner_type,
            owner_id=payload.owner_id,
        )
        session.add(resource)
        await session.flush()
        await session.commit()
        response.headers["Location"] = f"/resources/{resource.id}"
        return _serialize_resource(resource)


@router.patch(
    "/resources/{resource_id}",
    tags=["Resource"],
    summary="Update resource",
    description="Updates the resource URL, type, or sort order.",
    status_code=200,
    response_model=ResourceRead,
    response_model_exclude_none=True,
    response_description="Updated resource object.",
    responses={
        400: RESOURCE_BAD_REQUEST_RESPONSE,
        401: standarts.UNAUTHORIZED_RESPONSE_SPEC,
        403: standarts.FORBIDDEN_RESPONSE_SPEC,
        404: RESOURCE_NOT_FOUND_RESPONSE,
    },
)
async def patch_resource(
    request: Request,
    resource_id: int,
    payload: ResourcePatch,
) -> ResourceRead:
    data = payload.model_dump(exclude_unset=True)
    ensure_non_empty_patch(data)
    ensure_fields_not_none(
        request,
        data,
        ("type", "url", "sort_order"),
        detail="Resource patch fields cannot be null.",
    )

    async with catalog.AsyncSessionLocal() as session:
        resource = await session.get(catalog.Resource, resource_id)
        if resource is None:
            _raise_resource_not_found(request)

        await _require_owner_access(request, str(resource.owner_type), int(resource.owner_id), edit=True)
        if resource.owner_type == "games":
            from open_workshop_manager.games.deletion import require_active_game
            await require_active_game(session, resource.owner_id, request)

        if "url" in data:
            url = str(data["url"])
            if not url.startswith("http"):
                raise standarts.PayloadTooLargeError(
                    detail="Incorrect URL.",
                    instance=str(request.url),
                    code="RESOURCE_URL_INVALID",
                    context={"field": "url"},
                )
            if str(resource.url).startswith("local/") and not await tools.storage_file_delete(
                type="resource", path=str(resource.url).replace("local/", "")
            ):
                raise standarts.InternalServerError(
                    detail="Failed to delete old resource file.",
                    instance=str(request.url),
                    code="STORAGE_DELETE_FAILED",
                )
            resource.url = url
            resource.size = None

        if "type" in data:
            resource.type = str(data["type"])
        if "sort_order" in data:
            resource.sort_order = int(data["sort_order"])

        resource.date_event = datetime.now()
        await session.commit()
        return _serialize_resource(resource)


@router.delete(
    "/resources/{resource_id}",
    tags=["Resource"],
    summary="Delete resource",
    description="Deletes a resource and its local storage file, if any.",
    status_code=204,
    responses={
        401: standarts.UNAUTHORIZED_RESPONSE_SPEC,
        403: standarts.FORBIDDEN_RESPONSE_SPEC,
        404: RESOURCE_NOT_FOUND_RESPONSE,
    },
)
async def delete_resource(request: Request, resource_id: int) -> Response:
    async with catalog.AsyncSessionLocal() as session:
        resource = await session.get(catalog.Resource, resource_id)
        if resource is None:
            _raise_resource_not_found(request)

        await _require_owner_access(request, str(resource.owner_type), int(resource.owner_id), edit=True)

        if str(resource.url).startswith("local/"):
            if not await tools.storage_file_delete(
                type="resource", path=str(resource.url).replace("local/", "")
            ):
                raise standarts.InternalServerError(
                    detail="Failed to delete resource file.",
                    instance=str(request.url),
                    code="STORAGE_DELETE_FAILED",
                )

        await session.execute(delete(catalog.Resource).where(catalog.Resource.id == resource_id))
        await session.commit()

    return Response(status_code=204)
