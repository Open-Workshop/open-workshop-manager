"""Maintain the published mod count for each game."""

from sqlalchemy import func, update

from open_workshop_manager.sql_logic import sql_catalog as catalog


async def adjust_game_mod_count(session, game_id: int, delta: int) -> None:
    await session.execute(
        update(catalog.Game)
        .where(catalog.Game.id == game_id)
        .values(mods_count=func.coalesce(catalog.Game.mods_count, 0) + delta)
    )
