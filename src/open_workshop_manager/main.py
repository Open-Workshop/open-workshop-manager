import asyncio
import datetime
import logging
import time
from collections.abc import MutableMapping
from typing import cast

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode
from sqlalchemy import delete, or_, select
from starlette.types import ASGIApp, Receive, Scope, Send

from open_workshop_manager import mod_events, outbound_http
from open_workshop_manager import settings as config
from open_workshop_manager import standarts, tools
from open_workshop_manager.access.api_callback import router as access_callback_router
from open_workshop_manager.access.api_rights import router as rights_router
from open_workshop_manager.app.api_catalog_statistics import (
    router as catalog_statistics_router,
)
from open_workshop_manager.association.api_association_control import (
    router as association_control_router,
)
from open_workshop_manager.association.api_association_getter import (
    router as association_getter_router,
)
from open_workshop_manager.games import deletion as game_deletion
from open_workshop_manager.games.api_game import router as game_router
from open_workshop_manager.games.api_genre import router as genre_router
from open_workshop_manager.logging_setup import setup_logging
from open_workshop_manager.modpacks.api_modpack import router as modpack_router
from open_workshop_manager.mods import file_deletion
from open_workshop_manager.mods.api_mod import router as mod_router
from open_workshop_manager.mods.api_mod_build import router as mod_build_router
from open_workshop_manager.mods.api_resource import router as resource_router
from open_workshop_manager.mods.api_tag import router as tag_router
from open_workshop_manager.mods.api_tag_group import router as tag_group_router
from open_workshop_manager.mods.versions import router as version_router
from open_workshop_manager.social import profile_deletion
from open_workshop_manager.social.api_profile import router as profile_router
from open_workshop_manager.social.api_session import router as session_router
from open_workshop_manager.sql_logic import sql_account as account
from open_workshop_manager.sql_logic import sql_catalog as catalog
from open_workshop_manager.telemetry import setup_uptrace_telemetry
from open_workshop_manager.uploads import api_uploads as upload_api
from open_workshop_manager.uploads import provider_avatar
from open_workshop_manager.uploads.api_uploads import router as upload_router

setup_logging()
logger = logging.getLogger(__name__)

CLEANUP_INTERVAL_SECONDS = 600
CLEANUP_STALE_SECONDS = 2 * 60 * 60
# A created job may be waiting in Storage or processing after its browser
# disconnected. Deleting it based on the JWT expiry can lose a real upload.
UPLOAD_JOB_CLEANUP_STATUSES = {"failed", "completed", "expired"}
_cleanup_task: asyncio.Task | None = None
_provider_avatar_task: asyncio.Task | None = None
_game_deletion_task: asyncio.Task | None = None
_file_deletion_task: asyncio.Task | None = None
_profile_deletion_task: asyncio.Task | None = None


async def _cleanup_stale_mods_once() -> None:
    cutoff = datetime.datetime.now() - datetime.timedelta(seconds=CLEANUP_STALE_SECONDS)
    async with catalog.AsyncSessionLocal() as session:
        active_upload = select(catalog.UploadJob.id).where(
            catalog.UploadJob.kind == "mod_archive",
            catalog.UploadJob.owner_id == catalog.Mod.id,
            catalog.UploadJob.status == "created",
        ).exists()
        stale_result = await session.execute(
            select(catalog.Mod.id)
            .where(catalog.Mod.condition == 1)
            .where(catalog.Mod.date_creation < cutoff)
            .where(~active_upload)
            .where(
                ~select(catalog.ModBuild.id)
                .where(
                    catalog.ModBuild.mod_id == catalog.Mod.id,
                    catalog.ModBuild.status.in_(("staging", "draft")),
                )
                .exists()
            )
            .with_for_update()
        )
        stale_ids = list(stale_result.scalars().all())
        if not stale_ids:
            return
        await session.execute(
            delete(catalog.mods_tags).where(catalog.mods_tags.c.mod_id.in_(stale_ids))
        )
        await session.execute(
            delete(account.mod_and_author).where(
                account.mod_and_author.c.mod_id.in_(stale_ids)
            )
        )
        await session.execute(delete(catalog.Mod).where(catalog.Mod.id.in_(stale_ids), ~active_upload))
        await session.commit()

    logger.info("Cleanup stale mods deleted count=%s", len(stale_ids))


async def _cleanup_expired_upload_jobs_once() -> None:
    build = catalog.ModBuild
    has_settings = or_(
        select(catalog.build_tags.c.build_id)
        .where(catalog.build_tags.c.build_id == build.id).exists(),
        select(catalog.BuildRelation.id)
        .where(catalog.BuildRelation.build_id == build.id).exists(),
    )
    staging = select(build.id).where(
        build.job_id == catalog.UploadJob.id, build.status == "staging"
    )
    cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(
        seconds=CLEANUP_STALE_SECONDS
    )
    async with catalog.AsyncSessionLocal() as session:
        stale_result = await session.execute(
            select(catalog.UploadJob)
            .where(catalog.UploadJob.expires_at.is_not(None))
            .where(catalog.UploadJob.expires_at < cutoff)
            .where(catalog.UploadJob.status.in_(UPLOAD_JOB_CLEANUP_STATUSES))
            # Configured builds can be waiting indefinitely. Don't load their
            # old credentials into memory on every cleanup pass.
            .where(~staging.where(has_settings).exists())
        )
        stale_jobs = list(stale_result.scalars().all())

    if not stale_jobs:
        return

    stale_ids = [str(job.id) for job in stale_jobs]

    async with catalog.AsyncSessionLocal() as session:
        resource_ids = {
            int(job.resource_id)
            for job in stale_jobs
            if str(getattr(job, "kind", "") or "") == "resource_image"
            and str(getattr(job, "mode", "") or "") == "create"
            and str(getattr(job, "status", "") or "") in {"created", "failed"}
            and job.resource_id is not None
        }
        if resource_ids:
            # Check the URL in the DELETE itself so a completed upload is never
            # removed between a preliminary SELECT and the deletion.
            await session.execute(
                delete(catalog.Resource).where(
                    catalog.Resource.id.in_(resource_ids),
                    or_(catalog.Resource.url == "", catalog.Resource.url.is_(None)),
                )
            )
        abandoned = [
            job.id
            for job in stale_jobs
            if job.kind == "mod_archive" and job.status in ("expired", "failed")
        ]
        if abandoned:
            # Decide under the build lock used by PATCH. Saved fields belong
            # to the editor, independently of the temporary archive.
            await session.execute(
                delete(build).where(
                    build.job_id.in_(abandoned), build.status == "staging", ~has_settings,
                ).execution_options(synchronize_session=False)
            )
        cleanup = delete(catalog.UploadJob).where(
            catalog.UploadJob.id.in_(stale_ids),
            catalog.UploadJob.status.in_(UPLOAD_JOB_CLEANUP_STATUSES),
        )
        if abandoned:
            # The editor needs the old job id to restart on the same build.
            cleanup = cleanup.where(~staging.exists())
        await session.execute(cleanup.execution_options(synchronize_session=False))
        await session.commit()

    for upload_id in stale_ids:
        upload_api.UPLOAD_JOBS.pop(upload_id, None)

    logger.info("Checked expired upload jobs count=%s", len(stale_ids))


async def _retire_abandoned_upload_jobs_once() -> None:
    """Retire expired created jobs only after Loader prevents late admission."""
    cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(
        seconds=CLEANUP_STALE_SECONDS
    )
    async with catalog.AsyncSessionLocal() as session:
        result = await session.execute(
            select(catalog.UploadJob.id)
            .where(catalog.UploadJob.status == "created")
            .where(catalog.UploadJob.expires_at.is_not(None))
            .where(catalog.UploadJob.expires_at < cutoff)
            .where(~select(catalog.ProviderAvatarImport.id).where(catalog.ProviderAvatarImport.job_id == catalog.UploadJob.id).exists())
        )
        candidates = list(result.scalars())
    for job_id in candidates:
        try:
            async with catalog.AsyncSessionLocal() as session:
                locked_result = await session.execute(
                    select(catalog.UploadJob)
                    .where(catalog.UploadJob.id == job_id)
                    .where(catalog.UploadJob.status == "created")
                    .where(catalog.UploadJob.expires_at < cutoff)
                    .where(
                        ~select(catalog.ProviderAvatarImport.id)
                        .where(
                            catalog.ProviderAvatarImport.job_id == catalog.UploadJob.id
                        )
                        .exists()
                    )
                    .with_for_update()
                )
                job = locked_result.scalar_one_or_none()
                if job is None:
                    continue
                if not await tools.storage_retire_abandoned_job(str(job_id)):
                    continue
                # Only Loader can confirm the old ticket cannot be used again.
                job.status = "expired" if job.kind == "mod_archive" else "failed"
                await session.commit()
                upload_api.UPLOAD_JOBS.pop(str(job_id), None)
        except Exception:
            logger.exception("Retiring stale upload job deferred job_id=%s", job_id)


async def _run_cleanup_cycle() -> None:
    tracer = trace.get_tracer(__name__)
    with tracer.start_as_current_span("maintenance.cleanup") as span:
        try:
            await _cleanup_stale_mods_once()
        except Exception as exc:
            span.record_exception(exc)
            span.set_status(Status(StatusCode.ERROR))
            logger.exception("Cleanup stale mods failed")
        try:
            await _retire_abandoned_upload_jobs_once()
        except Exception as exc:
            span.record_exception(exc)
            span.set_status(Status(StatusCode.ERROR))
            logger.exception("Retiring abandoned upload jobs failed")
        try:
            await _cleanup_expired_upload_jobs_once()
        except Exception as exc:
            span.record_exception(exc)
            span.set_status(Status(StatusCode.ERROR))
            logger.exception("Cleanup expired upload jobs failed")


async def _cleanup_stale_mods_loop() -> None:
    while True:
        await _run_cleanup_cycle()
        await asyncio.sleep(CLEANUP_INTERVAL_SECONDS)


class CookieDefaultsMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_wrapper(message: MutableMapping[str, object]) -> None:
            if message["type"] == "http.response.start":
                headers = cast(list[tuple[bytes, bytes]], message.get("headers", []))
                new_headers: list[tuple[bytes, bytes]] = []
                cookie_domain = getattr(config, "COOKIE_DOMAIN", None)
                cookie_samesite = getattr(config, "COOKIE_SAMESITE", None)
                cookie_secure = bool(getattr(config, "COOKIE_SECURE", False))
                for name, value in headers:
                    if name.lower() == b"set-cookie":
                        cookie_str = value.decode("latin-1")
                        # Add Domain if not present
                        if cookie_domain and "Domain=" not in cookie_str:
                            cookie_str += f"; Domain={cookie_domain}"
                        # Optionally add SameSite if not present (though Starlette defaults to Lax)
                        if cookie_samesite and "SameSite=" not in cookie_str:
                            cookie_str += f"; SameSite={cookie_samesite}"
                        if cookie_secure and "Secure" not in cookie_str:
                            cookie_str += "; Secure"
                        value = cookie_str.encode("latin-1")
                    new_headers.append((name, value))
                message["headers"] = new_headers
            await send(message)

        await self.app(scope, receive, send_wrapper)


app = FastAPI(
    title="OpenWorkshop.Manager",
    openapi_url="/openapi.json",
    contact={
        "name": "Contacts",
        "url": "https://github.com/Open-Workshop/open-workshop-manager",
        "email": "miskler@yandex.ru",
    },
    license_info={
        "name": "MPL-2.0 license",
        "identifier": "MPL-2.0",
    },
    description="""
    OpenWorkshop.Manager - это оркестратор "сервисного монолита" OpenWorkshop.
    HTTP API здесь намеренно разделён на два слоя: ресурсный REST-контур для сущностей
    и command/RPC-контур для workflow-операций. Версионирование и legacy-совместимость
    не поддерживаются: контракт считается единым и ломающе обновляемым.

    Оркестратор имеет зависимые микросервисы: MySQL *(заблокирован для использования вне оркестратора)*, Storage *(файловый сервер к которому можно обращаться напрямую)*.
    """,
    redoc_url="/",
    docs_url="/docs",
)
# setup_uptrace_telemetry(app)
standarts.install_exception_handlers(app)


@app.get("/healthz", include_in_schema=False)
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.middleware("http")
async def log_requests(request: Request, call_next):
    start_time = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        duration_ms = (time.perf_counter() - start_time) * 1000
        logger.exception(
            "HTTP %s %s -> 500 (%.2fms)",
            request.method,
            request.url.path,
            duration_ms,
        )
        raise

    duration_ms = (time.perf_counter() - start_time) * 1000
    client = request.client.host if request.client else "-"
    logger.info(
        "HTTP %s %s -> %s (%.2fms) client=%s",
        request.method,
        request.url.path,
        response.status_code,
        duration_ms,
        client,
    )
    return response

app.add_middleware(
    CORSMiddleware,
    allow_origins=(
        lambda: list(
            dict.fromkeys(
                list(
                    getattr(
                        config,
                        "CORS_ORIGINS",
                        [
                            "https://openworkshop.miskler.ru",
                            "https://api.openworkshop.miskler.ru",
                        ],
                    )
                )
                + (
                    list(
                        getattr(
                            config,
                            "LOCALHOST_CORS_ORIGINS",
                            [
                                "http://localhost:3000",
                                "http://127.0.0.1:3000",
                                "http://localhost:5173",
                                "http://127.0.0.1:5173",
                                "http://localhost:8080",
                                "http://127.0.0.1:8080",
                            ],
                        )
                    )
                    if bool(getattr(config, "ALLOW_LOCALHOST_CORS", False))
                    else []
                )
            )
        )
    )(),
    allow_credentials=True,  # КРИТИЧЕСКИ ВАЖНО для кук
    allow_methods=["*"],  # Разрешить все методы
    allow_headers=["*"],  # Разрешить все заголовки
    expose_headers=[
        "Content-Type",
        "Content-Disposition",
        "Location",
        "X-Upload-Job",
        "X-Progress-WS",
    ],  # Какие заголовки доступны JS
)
app.add_middleware(CookieDefaultsMiddleware)


@app.on_event("startup")
async def _start_cleanup_task() -> None:
    global _cleanup_task, _provider_avatar_task, _game_deletion_task, _profile_deletion_task, _file_deletion_task
    config.provider_avatar_max_bytes()
    config.provider_avatar_retry_seconds()
    config.provider_avatar_timeout_seconds()
    config.storage_callback_retry_seconds()
    config.transfer_jwt_ttl_seconds()
    config.storage_timeout_seconds()
    config.storage_delete_timeout_seconds()
    config.game_deletion_retry_seconds()
    config.profile_deletion_retry_seconds()
    if not config.STORAGE_URL or not config.STORAGE_INTERNAL_URL or not config.TRANSFER_JWT_SECRET:
        raise ValueError("STORAGE_URL, STORAGE_INTERNAL_URL and TRANSFER_JWT_SECRET are required")
    await outbound_http.start()
    if _cleanup_task is None:
        tracer = trace.get_tracer(__name__)
        with tracer.start_as_current_span("startup.initialize"):
            await asyncio.gather(
                account.init_models(),
                catalog.init_models(),
                mod_events.start(),
            )
        _cleanup_task = asyncio.create_task(_cleanup_stale_mods_loop())
        _provider_avatar_task = asyncio.create_task(provider_avatar.run())
        _game_deletion_task = asyncio.create_task(game_deletion.run())
        _file_deletion_task = asyncio.create_task(file_deletion.run())
        _profile_deletion_task = asyncio.create_task(profile_deletion.run())


@app.on_event("shutdown")
async def _stop_cleanup_task() -> None:
    global _cleanup_task, _provider_avatar_task, _game_deletion_task, _profile_deletion_task, _file_deletion_task
    if _file_deletion_task:
        _file_deletion_task.cancel()
        try:
            await _file_deletion_task
        except asyncio.CancelledError:
            pass
        _file_deletion_task = None
    if _profile_deletion_task:
        _profile_deletion_task.cancel()
        try:
            await _profile_deletion_task
        except asyncio.CancelledError:
            pass
        _profile_deletion_task = None
    if _game_deletion_task:
        _game_deletion_task.cancel()
        try:
            await _game_deletion_task
        except asyncio.CancelledError:
            pass
        _game_deletion_task = None
    if _provider_avatar_task:
        _provider_avatar_task.cancel()
        try:
            await _provider_avatar_task
        except asyncio.CancelledError:
            pass
        _provider_avatar_task = None
    if _cleanup_task:
        _cleanup_task.cancel()
        try:
            await _cleanup_task
        except asyncio.CancelledError:
            pass
        _cleanup_task = None
    await mod_events.stop()
    await outbound_http.stop()

# Static association paths such as /mods/tags must precede /mods/{mod_id}.
app.include_router(association_getter_router)
app.include_router(game_router)
app.include_router(mod_build_router)
app.include_router(version_router)
app.include_router(mod_router)
app.include_router(modpack_router)
app.include_router(genre_router)
app.include_router(tag_router)
app.include_router(tag_group_router)
app.include_router(resource_router)
app.include_router(upload_router)
app.include_router(association_control_router)
app.include_router(catalog_statistics_router)
app.include_router(access_callback_router)
app.include_router(rights_router)
app.include_router(profile_router)
app.include_router(session_router)

setup_uptrace_telemetry(app)
