"""Durable, bounded import of avatars supplied by OAuth providers."""
from __future__ import annotations

import asyncio
import datetime
import hashlib
import logging
import uuid
from dataclasses import dataclass
from urllib.parse import urlsplit

import aiohttp
from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode
from sqlalchemy import select, text

from open_workshop_manager import outbound_http
from open_workshop_manager import settings as config
from open_workshop_manager import tools
from open_workshop_manager.sql_logic import sql_account as account
from open_workshop_manager.sql_logic import sql_catalog as catalog

logger = logging.getLogger(__name__)


def valid_provider_url(value: str) -> bool:
    if not value or len(value) > 2048:
        return False
    try:
        parsed = urlsplit(value)
        host = parsed.hostname or ""
        return (parsed.scheme == "https" and parsed.port in (None, 443)
                and parsed.username is None and parsed.password is None
                and not parsed.fragment
                and (host == "avatars.yandex.net" or host.endswith(".googleusercontent.com")))
    except ValueError:
        return False


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)


def _job(job_id: str, user_id: int) -> catalog.UploadJob:
    ttl = config.transfer_jwt_ttl_seconds()
    return catalog.UploadJob(
        id=job_id, kind="profile_avatar", status="created",
        transfer_url=f"{config.STORAGE_URL}/transfer/upload", ws_url="",
        expires_at=_now() + datetime.timedelta(seconds=ttl),
        owner_type="profile", owner_id=user_id, mode="provider", resource_id=None,
    )


async def enqueue(user_id: int, source_url: str) -> bool:
    """Store only a provider URL and job metadata, before obtaining any bytes."""
    if user_id <= 0 or not valid_provider_url(source_url):
        return False
    maximum = config.provider_avatar_max_bytes()
    job_id = uuid.uuid4().hex
    import_id = str(uuid.uuid4())
    async with catalog.AsyncSessionLocal() as session:
        user = await session.get(account.Account, user_id, with_for_update=True)
        if user is None or not user.username:
            return False
        session.add(_job(job_id, user_id))
        await session.flush()
        session.add(catalog.ProviderAvatarImport(
            id=import_id, job_id=job_id, user_id=user_id,
            source_url=source_url, max_bytes=maximum,
            created_at=_now(), next_attempt_at=_now(),
        ))
        await session.commit()
    span = trace.get_current_span()
    span.set_attribute("ow.storage.job.id", str(uuid.UUID(job_id)))
    span.set_attribute("ow.storage.import.id", import_id)
    return True


@dataclass(frozen=True)
class _Import:
    id: str
    job_id: str
    user_id: int
    source_url: str
    max_bytes: int
    reset_pending: bool = False


async def _next() -> _Import | None:
    async with catalog.AsyncSessionLocal() as session:
        row = (await session.execute(
            select(catalog.ProviderAvatarImport)
            .where(catalog.ProviderAvatarImport.next_attempt_at <= _now())
            .order_by(catalog.ProviderAvatarImport.next_attempt_at,
                      catalog.ProviderAvatarImport.created_at,
                      catalog.ProviderAvatarImport.id)
            .limit(1).with_for_update()
        )).scalar_one_or_none()
        if row is None:
            return None
        job = await session.get(catalog.UploadJob, row.job_id, with_for_update=True)
        if (job is None or job.status != "created" or job.kind != "profile_avatar"
                or job.owner_type != "profile" or job.owner_id != row.user_id
                or job.mode != "provider" or row.max_bytes <= 0):
            await session.delete(row)
            await session.commit()
            return None
        row.next_attempt_at = _now() + datetime.timedelta(seconds=config.provider_avatar_retry_seconds())
        job.expires_at = _now() + datetime.timedelta(seconds=config.transfer_jwt_ttl_seconds())
        result = _Import(str(row.id), str(row.job_id), int(row.user_id), str(row.source_url), int(row.max_bytes), bool(row.reset_pending))
        await session.commit()
        return result


async def _finish(item: _Import, *, failed: bool) -> None:
    async with catalog.AsyncSessionLocal() as session:
        row = await session.get(catalog.ProviderAvatarImport, item.id, with_for_update=True)
        if row is None or row.job_id != item.job_id:
            return
        job = await session.get(catalog.UploadJob, item.job_id, with_for_update=True)
        if failed and job is not None and job.status == "created":
            job.status = "failed"
        await session.delete(row)
        await session.commit()


async def _rotate(item: _Import) -> None:
    """A released ticket is a tombstone; restart with a new upload ID."""
    new_id = None
    async with catalog.AsyncSessionLocal() as session:
        row = await session.get(catalog.ProviderAvatarImport, item.id, with_for_update=True)
        if row is None or row.job_id != item.job_id:
            return
        old = await session.get(catalog.UploadJob, item.job_id, with_for_update=True)
        user = await session.get(account.Account, item.user_id, with_for_update=True)
        if user is None or not user.username:
            if old is not None and old.status == "created":
                old.status = "failed"
            await session.delete(row)
        elif old is None or old.status != "created":
            await session.delete(row)
        else:
            old.status = "failed"
            new_id = uuid.uuid4().hex
            session.add(_job(new_id, item.user_id))
            await session.flush()
            row.job_id = new_id
            row.reset_pending = False
            row.next_attempt_at = _now()
        await session.commit()
    if new_id is not None:
        trace.get_current_span().set_attribute(
            "ow.storage.job.next_id", str(uuid.UUID(new_id))
        )


def _token(item: _Import) -> str:
    ttl = config.transfer_jwt_ttl_seconds()
    token = tools.create_transfer_jwt({
        "job_id": item.job_id, "aud": "storage", "iss": "manager",
        "transfer_kind": "img", "storage_type": "avatar", "file_kind": "img",
        "callback_action": "avatar_set", "callback_context": {"user_id": item.user_id},
        "target_path": f"{item.user_id}.webp", "queue_priority": "service",
        "reservation_max_bytes": item.max_bytes,
    }, audience="storage", ttl_seconds=ttl)
    if not token:
        raise RuntimeError("provider-avatar transfer credential unavailable")
    return token


async def _request_reset(item: _Import) -> None:
    # Do not keep touching an unrecoverable reservation. Loader first confirms
    # its old attempt is gone; only then may a new ID be issued.
    async with catalog.AsyncSessionLocal() as session:
        row = await session.get(catalog.ProviderAvatarImport, item.id, with_for_update=True)
        if row is not None and row.job_id == item.job_id:
            row.reset_pending = True
            await session.commit()


async def _process(item: _Import) -> None:
    if not valid_provider_url(item.source_url) or item.max_bytes <= 0:
        await _finish(item, failed=True)
        return
    if item.reset_pending:
        if await tools.storage_retire_abandoned_job(item.job_id):
            await _rotate(item)
        return
    async with account.AsyncSessionLocal() as session:
        user = await session.get(account.Account, item.user_id)
        if user is None or not user.username or user.avatar_url:
            await _finish(item, failed=True)
            return
    timeout = aiohttp.ClientTimeout(total=config.provider_avatar_timeout_seconds())
    headers = {"Authorization": f"Bearer {_token(item)}"}
    async with outbound_http.session_scope(name="storage", timeout=timeout) as storage:
        async with storage.post(f"{config.STORAGE_INTERNAL_URL}/transfer/prepare", json={"size": item.max_bytes}, headers=headers, timeout=timeout) as response:
            if response.status != 200:
                if response.status == 409:
                    await _request_reset(item)
                logger.warning("Provider avatar admission deferred import_id=%s status=%s", item.id, response.status)
                return
            admission = await response.json()
        status = admission.get("status") if isinstance(admission, dict) else None
        if status == "expired":
            await _rotate(item)
            return
        if status == "stored":
            await _finish(item, failed=False)
            return
        if status != "ready":
            return
        # A slot is durably reserved before the provider response is read.
        async with outbound_http.session_scope(name="external", timeout=timeout) as external:
            async with external.get(item.source_url, timeout=timeout, allow_redirects=False) as response:
                if 300 <= response.status < 500 and response.status not in (408, 429):
                    logger.warning("Provider avatar source rejected import_id=%s status=%s", item.id, response.status)
                    await _finish(item, failed=True)
                    return
                if response.status != 200:
                    return
                if response.content_length is not None and response.content_length > item.max_bytes:
                    await _finish(item, failed=True)
                    return
                data = bytearray()
                async for chunk in response.content.iter_chunked(64 * 1024):
                    if len(data) + len(chunk) > item.max_bytes:
                        await _finish(item, failed=True)
                        return
                    data.extend(chunk)
        if not data:
            await _finish(item, failed=True)
            return
        # A slow provider response can outlive the first short-lived token.
        upload_headers = {"Authorization": f"Bearer {_token(item)}", "Content-Type": "application/octet-stream"}
        async with storage.post(f"{config.STORAGE_INTERNAL_URL}/transfer/upload", data=data,
                                headers=upload_headers,
                                timeout=timeout) as response:
            if response.status == 202:
                await _finish(item, failed=False)
            else:
                if response.status == 409:
                    await _request_reset(item)
                logger.warning("Provider avatar upload deferred import_id=%s status=%s", item.id, response.status)


async def process_once() -> bool:
    # One processor across Manager instances; an interrupted process releases
    # the connection-scoped lock and its durable row remains eligible later.
    async with catalog.async_engine.connect() as connection:
        database = (await connection.execute(text("SELECT DATABASE()"))).scalar()
        if not database:
            raise RuntimeError("provider-avatar catalog database is not selected")
        lock_name = "ow:avatar:" + hashlib.sha256(database.encode()).hexdigest()[:32]
        acquired = (await connection.execute(text("SELECT GET_LOCK(:name, 0)"), {"name": lock_name})).scalar()
        if acquired != 1:
            return False
        try:
            item = await _next()
            if item is not None:
                # This is its own durable operation, linked to upload requests
                # by job ID rather than pretending to be a synchronous child.
                with trace.get_tracer(__name__).start_as_current_span(
                    "Storage: import provider avatar",
                    attributes={"ow.storage.job.id": str(uuid.UUID(item.job_id)),
                                "ow.storage.import.id": item.id,
                                "user.id": str(item.user_id)},
                ) as span:
                    try:
                        await _process(item)
                    except Exception as error:
                        span.set_status(Status(StatusCode.ERROR))
                        logger.warning("Provider avatar import deferred import_id=%s error=%s",
                                       item.id, type(error).__name__)
                        return False
            return item is not None
        finally:
            try:
                released = (await connection.execute(text("SELECT RELEASE_LOCK(:name)"), {"name": lock_name})).scalar()
                if released != 1:
                    await connection.invalidate()
            except BaseException:
                await asyncio.shield(connection.invalidate())
                raise


async def run() -> None:
    while True:
        try:
            if await process_once():
                continue
        except Exception as error:
            logger.warning("Provider avatar import deferred error=%s", type(error).__name__)
        await asyncio.sleep(config.provider_avatar_retry_seconds())
