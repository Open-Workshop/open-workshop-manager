"""Finish hidden profile deletions after avatar cleanup succeeds."""

from __future__ import annotations

import asyncio
import datetime
import logging

from sqlalchemy import insert, or_, select

from open_workshop_manager import settings, tools
from open_workshop_manager.sql_logic import sql_account as account
from open_workshop_manager.sql_logic import sql_catalog as catalog

logger = logging.getLogger(__name__)


async def process_one() -> bool:
    now = datetime.datetime.now()
    async with account.AsyncSessionLocal() as session:
        deletion = (
            await session.execute(
                select(account.ProfileDeletion)
                .where(
                    or_(
                        account.ProfileDeletion.retry_at.is_(None),
                        account.ProfileDeletion.retry_at <= now,
                    )
                )
                .order_by(
                    account.ProfileDeletion.retry_at, account.ProfileDeletion.account_id
                )
                .limit(1)
                .with_for_update(skip_locked=True)
            )
        ).scalar_one_or_none()
        if deletion is None:
            return False
        user = await session.get(
            account.Account, deletion.account_id, with_for_update=True
        )
        deletion.retry_at = now + datetime.timedelta(
            seconds=settings.profile_deletion_retry_seconds()
        )
        active_upload = await session.scalar(
            select(catalog.UploadJob.id)
            .where(
                catalog.UploadJob.kind == "profile_avatar",
                catalog.UploadJob.owner_type == "profile",
                catalog.UploadJob.owner_id == deletion.account_id,
                catalog.UploadJob.status == "created",
            )
            .limit(1)
        )
        if active_upload is not None:
            # An upload started before hiding can still publish a WebP.
            deletion.cleanup_webp = True
            await session.commit()
            return True
        paths = {deletion.avatar_path} if deletion.avatar_path else set()
        if deletion.cleanup_webp:
            paths.add(f"{deletion.account_id}.webp")
        for path in sorted(paths):
            try:
                removed = await tools.storage_file_delete(type="avatar", path=path)
            except Exception:
                logger.exception(
                    "Avatar deletion failed account_id=%s", deletion.account_id
                )
                removed = False
            if not removed:
                await session.commit()
                return True
        if user is not None:
            await session.execute(
                insert(account.blocked_account_creation).values(
                    yandex_id=user.yandex_id,
                    google_id=user.google_id,
                    forget=datetime.datetime.now() + datetime.timedelta(days=5),
                )
            )
            user.yandex_id = None
            user.google_id = None
            user.password_hash = None
        await session.delete(deletion)
        await session.commit()
        return True


async def run() -> None:
    while True:
        try:
            if await process_one():
                continue
        except Exception:
            logger.exception("Profile deletion worker failed")
        await asyncio.sleep(settings.profile_deletion_retry_seconds())
