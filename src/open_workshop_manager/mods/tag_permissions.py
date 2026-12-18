"""Authorization for game-owned tags and groups."""

from fastapi import Request

from open_workshop_manager import tools


async def require_game_tag_access(request: Request, game_id: int) -> None:
    access = await tools.access_game_action(request=request, game_id=game_id)
    tools.require_access_right(request, access, access.edit.tags)
