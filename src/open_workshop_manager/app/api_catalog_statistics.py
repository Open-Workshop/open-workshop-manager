from fastapi import APIRouter
from sqlalchemy import func, select

from open_workshop_manager.mods.versions import with_card_build
from open_workshop_manager.sql_logic import sql_account as account
from open_workshop_manager.sql_logic import sql_catalog as catalog

router = APIRouter()


@router.get(
    "/catalog/statistics",
    tags=["Catalog Statistics"],
    summary="Get catalog statistics",
    description="Returns anonymous aggregated catalog statistics for the UI.",
    status_code=200,
)
async def get_catalog_statistics():
    async with catalog.AsyncSessionLocal() as catalog_session:
        mods_count, mods_direct_size, mods_torrent_size, mods_size_unpacked = (
            await catalog_session.execute(
                with_card_build(
                    select(
                        func.count(catalog.Mod.id),
                        func.coalesce(func.sum(catalog.ModBuild.size_direct), 0),
                        func.coalesce(func.sum(catalog.ModBuild.size_torrent), 0),
                        func.coalesce(func.sum(catalog.ModBuild.size_unpacked), 0),
                    ).select_from(catalog.Mod)
                ).where(catalog.Mod.condition == 0)
            )
        ).one()

        resources_size = (
            await catalog_session.scalar(
                select(func.coalesce(func.sum(catalog.Resource.size), 0))
            )
            or 0
        )

    async with account.AsyncSessionLocal() as account_session:
        users_count = await account_session.scalar(
            select(func.count(account.Account.id))
        )
        users_count = users_count or 0

    return {
        "mods_count": int(mods_count),
        "users_count": int(users_count),
        "database_size_direct_bytes": int(mods_direct_size),
        "database_size_torrent_bytes": int(mods_torrent_size),
        "database_size_unpacked_bytes": int(mods_size_unpacked),
        "resources_size_bytes": int(resources_size),
    }
