"""Persisted game deletion and guards for new work on deleting games."""

import asyncio
import datetime
import logging

from sqlalchemy import delete, or_, select

from open_workshop_manager import settings, standarts, tools
from open_workshop_manager.sql_logic import sql_catalog as catalog
from open_workshop_manager.sql_logic import sql_account as account

logger = logging.getLogger(__name__)


async def require_active_game(session, game_id: int, request) -> catalog.Game:
    game = await session.get(catalog.Game, game_id, with_for_update=True)
    if game is None:
        raise standarts.StandardAPIError(status_code=404, title="Not Found", detail="Game not found.", code="GAME_NOT_FOUND", instance=str(request.url))
    if game.condition != 0:
        raise standarts.ConflictError(detail="Game is being deleted.", code="GAME_DELETING", instance=str(request.url))
    return game


async def process_one() -> bool:
    now = datetime.datetime.now()
    async with catalog.AsyncSessionLocal() as session:
        game = (await session.execute(
            select(catalog.Game)
            .where(catalog.Game.condition == 1)
            .where(or_(catalog.Game.deletion_retry_at.is_(None), catalog.Game.deletion_retry_at <= now))
            .order_by(catalog.Game.deletion_retry_at, catalog.Game.id)
            .limit(1).with_for_update(skip_locked=True)
        )).scalar_one_or_none()
        if game is None:
            return False
        game.deletion_retry_at = now + datetime.timedelta(seconds=settings.game_deletion_retry_seconds())
        has_mod = await session.scalar(select(catalog.Mod.id).where(catalog.Mod.game == game.id).limit(1))
        has_modpack = await session.scalar(select(catalog.Modpack.id).where(catalog.Modpack.game == game.id).limit(1))
        active_upload = await session.scalar(
            select(catalog.UploadJob.id).join(catalog.Resource, catalog.UploadJob.resource_id == catalog.Resource.id)
            .where(catalog.Resource.owner_type == "games", catalog.Resource.owner_id == game.id,
                   catalog.UploadJob.kind == "resource_image", catalog.UploadJob.status == "created").limit(1)
        )
        if has_mod is not None or has_modpack is not None or active_upload is not None:
            await session.commit()
            return True
        resources = (await session.execute(select(catalog.Resource).where(
            catalog.Resource.owner_type == "games", catalog.Resource.owner_id == game.id
        ).order_by(catalog.Resource.id))).scalars().all()
        failed = False
        for resource in resources:
            if resource.url.startswith("local/"):
                try:
                    removed = await tools.storage_file_delete(type="resource", path=resource.url.removeprefix("local/"))
                except Exception:
                    logger.exception("Game resource deletion failed resource_id=%s", resource.id)
                    removed = False
                if not removed:
                    failed = True
                    continue
            await session.delete(resource)
        if not failed:
            await session.execute(catalog.game_genres.delete().where(catalog.game_genres.c.game_id == game.id))
            await session.execute(catalog.allowed_mods_tags.delete().where(catalog.allowed_mods_tags.c.game_id == game.id))
            await session.execute(delete(catalog.Tag).where(catalog.Tag.game_id == game.id))
            await session.execute(delete(catalog.TagGroup).where(catalog.TagGroup.game_id == game.id))
            await session.execute(account.game_and_author.delete().where(account.game_and_author.c.game_id == game.id))
            await session.execute(account.game_mod_moderators.delete().where(account.game_mod_moderators.c.game_id == game.id))
            await session.execute(delete(catalog.Game).where(catalog.Game.id == game.id))
        await session.commit()
        return True


async def run() -> None:
    while True:
        try:
            if await process_one():
                continue
        except Exception:
            logger.exception("Game deletion worker failed")
        await asyncio.sleep(settings.game_deletion_retry_seconds())
