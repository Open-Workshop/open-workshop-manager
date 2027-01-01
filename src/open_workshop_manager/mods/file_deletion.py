"""Remove mod files only after the catalog has committed their removal."""

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from open_workshop_manager import standarts, tools
from open_workshop_manager.sql_logic import sql_catalog as db

logger = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


async def lock_resource_owner(session: AsyncSession, mod_id: int) -> None:
    """Serialize resource creation with mod deletion after the access check."""
    if await session.get(db.Mod, mod_id, with_for_update=True) is None:
        raise standarts.NotFoundError(code="MOD_NOT_FOUND", detail="Mod not found.")


def archive_kind(fmt: str) -> str:
    return "jar" if fmt == "jar" else "archive"


def retire_file(session: AsyncSession, path: str, fmt: str) -> None:
    session.add(db.ModFileDeletion(id=str(uuid4()), kind=archive_kind(fmt), path=path, retry_at=_now()))


async def enqueue(session: AsyncSession, mod_id: int) -> None:
    """Called under the mod lock, in the same transaction as the catalog delete."""
    archives = (await session.execute(
        select(db.ModBuild.file_ref, db.ModBuild.pack_format).where(
            db.ModBuild.mod_id == mod_id, db.ModBuild.status != "staging"
        )
    )).all()
    owned = (db.Resource.owner_type == "mods", db.Resource.owner_id == mod_id)
    media = (
        await session.execute(
            select(db.Resource.id, db.Resource.url).where(*owned).with_for_update()
        )
    ).all()
    if media and await session.scalar(
        select(db.UploadJob.id)
        .where(
            db.UploadJob.kind == "resource_image",
            db.UploadJob.resource_id.in_([rid for rid, _ in media]),
            db.UploadJob.status == "created",
        )
        .limit(1)
    ):
        raise standarts.ConflictError(
            code="UPLOAD_PENDING", detail="Wait for pending uploads."
        )

    now = _now()
    paths = {(archive_kind(fmt), path) for path, fmt in archives}
    paths.update(
        ("resource", url.removeprefix("local/"))
        for _, url in media
        if url and url.startswith("local/")
    )
    for kind, path in paths:
        session.add(
            db.ModFileDeletion(id=str(uuid4()), kind=kind, path=path, retry_at=now)
        )
    await session.execute(delete(db.Resource).where(*owned))


async def process_one() -> bool:
    """Lease one item without holding a connection across the Storage call."""
    async with db.AsyncSessionLocal.begin() as session:
        task = await session.scalar(
            select(db.ModFileDeletion)
            .where(db.ModFileDeletion.retry_at <= _now())
            .order_by(db.ModFileDeletion.retry_at, db.ModFileDeletion.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if task is None:
            return False
        key, kind, path = task.id, task.kind, task.path
        task.retry_at = _now() + timedelta(minutes=2)
    if await tools.storage_file_delete(type=kind, path=path, request_id=key):
        async with db.AsyncSessionLocal.begin() as session:
            await session.execute(
                delete(db.ModFileDeletion).where(db.ModFileDeletion.id == key)
            )
    else:
        logger.warning("Mod file deletion deferred request_id=%s", key)
    return True


async def run() -> None:
    while True:
        try:
            if await process_one():
                continue
        except Exception:
            logger.exception("Could not process mod file deletion")
        await asyncio.sleep(10)
