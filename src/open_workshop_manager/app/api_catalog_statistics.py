import asyncio
from dataclasses import dataclass, field
from time import monotonic

from fastapi import APIRouter, Request, Response
from sqlalchemy import func, select

from open_workshop_manager import standarts, tools
from open_workshop_manager.api_models import ReadModel
from open_workshop_manager.mods.build_sizes import LISTED, select_files
from open_workshop_manager.sql_logic import sql_account as account
from open_workshop_manager.sql_logic import sql_catalog as catalog

router = APIRouter()


class CatalogStatistics(ReadModel):
    mods_count: int
    builds_count: int
    users_count: int
    database_size_direct_bytes: int | None
    database_size_torrent_bytes: int | None
    database_size_unpacked_bytes: int | None
    resources_size_bytes: int


@dataclass
class _Snapshot:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    expires: float = 0
    data: dict[str, int | None] | None = None


@router.get(
    "/catalog/statistics",
    tags=["Catalog Statistics"],
    summary="Get catalog statistics",
    response_model=CatalogStatistics,
    responses={
        401: standarts.UNAUTHORIZED_RESPONSE_SPEC,
        403: standarts.ADMIN_FORBIDDEN_RESPONSE_SPEC,
    },
)
async def get_catalog_statistics(
    request: Request, response: Response, include_unpublished: bool = False
):
    """Count listed mods and their published builds across all versions.

    Administrators can include all mods and completed files, including private
    mods, drafts and withdrawn builds. Each mod counts once even without files.
    Torrent bytes count unique payloads across mods. Unknown totals are null.
    User and resource totals are site-wide.
    """
    if include_unpublished:
        await tools.access_admin(request)
        response.headers["Cache-Control"] = "private, no-store"
    # The catalog scan can span hundreds of thousands of files. Share it only
    # within the same visibility scope, after authorization on every request.
    state = request.app.state
    if not hasattr(state, "catalog_statistics"):
        state.catalog_statistics = {False: _Snapshot(), True: _Snapshot()}
    snapshot = state.catalog_statistics[include_unpublished]
    async with snapshot.lock:
        if snapshot.data is None or monotonic() >= snapshot.expires:
            snapshot.data = await _collect(include_unpublished)
            snapshot.expires = monotonic() + 15
        return snapshot.data


async def _collect(include_unpublished: bool) -> dict[str, int | None]:
    async with catalog.AsyncSessionLocal() as session:
        mods = select(func.count(catalog.Mod.id))
        if not include_unpublished:
            mods = mods.where(*LISTED)
        mods_count = await session.scalar(mods)
        files = await select_files(session, include_unpublished=include_unpublished)
        resources_size = await session.scalar(select(func.sum(catalog.Resource.size)))

    async with account.AsyncSessionLocal() as session:
        users_count = await session.scalar(select(func.count(account.Account.id)))

    sizes = await files.sizes()
    return {
        "mods_count": int(mods_count or 0),
        "builds_count": sizes.builds_count,
        "users_count": int(users_count or 0),
        "database_size_direct_bytes": sizes.size_direct,
        "database_size_torrent_bytes": sizes.size_torrent,
        "database_size_unpacked_bytes": sizes.size_unpacked,
        "resources_size_bytes": int(resources_size or 0),
    }
