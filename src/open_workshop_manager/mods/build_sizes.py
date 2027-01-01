"""Sizes of one authorized selection of immutable build files across releases."""

from __future__ import annotations

import json
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from open_workshop_manager import tools
from open_workshop_manager.api_models import ReadModel
from open_workshop_manager.mods.file_deletion import archive_kind
from open_workshop_manager.sql_logic.sql_catalog import Mod, ModBuild, ModVersion

_MAX_REQUEST_BYTES = 32 * 1024 * 1024  # Loader /transfer/sizes body limit
LISTED = (Mod.condition == 0, Mod.public == 0)
PUBLISHED = (ModBuild.status == "published", ModVersion.status == "published")


class BuildSizes(ReadModel):
    builds_count: int
    size_direct: int | None
    size_torrent: int | None
    size_unpacked: int | None


@dataclass
class Selection:
    count: int
    direct: int | None
    unpacked: int | None
    torrent: int | None
    keys: bytes | None

    async def sizes(self) -> BuildSizes:
        unique = self.torrent
        if self.count > 1 or unique is None:
            unique = (
                await tools.storage_torrent_bytes(self.keys)
                if self.keys is not None
                else None
            )
            # Missing Storage data must never look like a zero or an inflated sum.
            if unique is not None and (
                (self.direct is not None and unique > self.direct)
                or (self.torrent is not None and unique > self.torrent)
            ):
                unique = None
        return BuildSizes(
            builds_count=self.count,
            size_direct=self.direct,
            size_unpacked=self.unpacked,
            size_torrent=unique,
        )


async def select_files(
    session: AsyncSession, *, include_unpublished: bool, mod_id: int | None = None
) -> Selection:
    """Read one snapshot in bounded batches. Never hold a DB connection waiting for Storage."""
    b = ModBuild
    query = select(
        b.id, b.pack_format, b.file_ref, b.size_direct, b.size_unpacked, b.size_torrent
    )
    if mod_id is not None:
        query = query.where(b.mod_id == mod_id)
    elif not include_unpublished:
        query = query.join(Mod, Mod.id == b.mod_id).where(*LISTED)
    if include_unpublished:
        query = query.where(b.status.in_(("draft", "published", "withdrawn")))
    else:
        query = query.join(ModVersion, ModVersion.id == b.version_id).where(*PUBLISHED)

    keys: bytearray | None = bytearray(b"[")
    count = 0
    direct = unpacked = torrent = 0
    cursor = 0
    while True:
        rows = (
            await session.execute(query.where(b.id > cursor).order_by(b.id).limit(4096))
        ).all()
        for cursor, fmt, ref, d, u, t in rows:
            if keys is not None:
                if count:
                    keys.extend(b",")
                keys.extend(json.dumps(f"{archive_kind(fmt)}/{ref}").encode())
                if len(keys) >= _MAX_REQUEST_BYTES:
                    keys = None
            count += 1
            direct = direct + d if direct is not None and d is not None else None
            unpacked = unpacked + u if unpacked is not None and u is not None else None
            torrent = torrent + t if torrent is not None and t is not None else None
        if len(rows) < 4096:
            break
    if keys is not None:
        keys.extend(b"]")
    return Selection(
        count, direct, unpacked, torrent, bytes(keys) if keys is not None else None
    )
