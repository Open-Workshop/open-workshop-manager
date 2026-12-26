"""Unified upload command routes."""

from __future__ import annotations

import datetime
import logging
import uuid
from urllib.parse import parse_qs, quote, urlsplit

import aiohttp
import jwt
from opentelemetry import trace
from fastapi import APIRouter, Header, Request, Response
from sqlalchemy import delete, func, select, update

from open_workshop_manager import mod_events, outbound_http
from open_workshop_manager import settings as config, standarts, tools
from open_workshop_manager.api_models import UploadCreate, UploadRead, UploadStatusRead, stringify_source_id
from open_workshop_manager.mods.author_counts import adjust_author_counts, is_listed
from open_workshop_manager.sql_logic import sql_account as account
from open_workshop_manager.sql_logic import sql_catalog as catalog

router = APIRouter()
logger = logging.getLogger(__name__)


def _retry_callback() -> Response:
    return Response(status_code=503, headers={"Retry-After": str(config.storage_callback_retry_seconds())})

UPLOAD_JOBS: dict[str, UploadRead] = {}

UPLOAD_BAD_REQUEST_RESPONSE = standarts.response_spec(
    standarts.build_problem(
        400,
        title="Bad Request",
        detail="The upload request contains invalid kind, mode, or payload data.",
        code="BAD_REQUEST",
    ),
    "Invalid upload request.",
)

UPLOAD_NOT_FOUND_RESPONSE = standarts.response_spec(
    standarts.build_problem(
        404,
        title="Not Found",
        detail="Upload not found.",
        code="UPLOAD_NOT_FOUND",
    ),
    "Upload job not found.",
)

UPLOAD_REFERENCE_NOT_FOUND_RESPONSE = standarts.response_spec(
    standarts.build_problem(
        404,
        title="Not Found",
        detail="Referenced owner or resource was not found.",
        code="NOT_FOUND",
    ),
    "Referenced owner or resource not found.",
)

VALID_UPLOAD_KINDS = {"mod_archive", "resource_image", "profile_avatar"}
VALID_UPLOAD_MODES = {"create", "replace"}
VALID_RESOURCE_OWNER_TYPES = {"mods", "games", "modpacks"}
VALID_IMAGE_CALLBACK_ACTIONS = {"avatar_set", "resource_add", "resource_edit"}
VALID_IMAGE_STORAGE_TYPES = {"avatar", "resource"}


def _trace_upload(job_id: str) -> None:
    """Use the same canonical job ID as Storage's queue and traces."""
    try:
        canonical_id = str(uuid.UUID(job_id))
    except (ValueError, TypeError, AttributeError):
        return
    trace.get_current_span().set_attribute("ow.storage.job.id", canonical_id)


def _raise_not_found(request: Request, code: str, detail: str) -> None:
    raise standarts.StandardAPIError(
        status_code=404,
        title="Not Found",
        detail=detail,
        code=code,
        instance=str(request.url),
    )


def _raise_bad_request(request: Request, detail: str, code: str = "BAD_REQUEST") -> None:
    raise standarts.StandardAPIError(
        status_code=400,
        title="Bad Request",
        detail=detail,
        code=code,
        instance=str(request.url),
    )


def _transfer_payload(job_id: str) -> dict[str, object]:
    return {
        "job_id": job_id,
        "aud": "storage",
        "iss": "manager",
    }


def _make_transfer_urls(job_id: str, token: str) -> tuple[str, str]:
    transfer_url = f"{config.STORAGE_URL}/transfer/upload?token={quote(token)}&job_id={job_id}"
    ws_url = f"{config.STORAGE_URL}/transfer/ws/{job_id}?token={quote(token)}"
    return transfer_url, ws_url


def _store_job(job: UploadRead) -> UploadRead:
    UPLOAD_JOBS[job.id] = job
    return job


def _upload_row(job: UploadRead) -> catalog.UploadJob:
    return catalog.UploadJob(
        id=job.id,
        kind=job.kind,
        status=job.status,
        transfer_url=job.transfer_url,
        ws_url=job.ws_url,
        expires_at=job.expires_at,
        owner_type=job.owner_type,
        owner_id=job.owner_id,
        mode=job.mode,
        resource_id=job.resource_id,
    )


async def _load_job(job_id: str, *, fresh: bool = False) -> UploadRead | None:
    job = None if fresh else UPLOAD_JOBS.get(job_id)
    if job is None:
        async with catalog.AsyncSessionLocal() as session:
            row = await session.get(catalog.UploadJob, job_id)
            if row is None:
                return None
            job = UploadRead.model_validate(row)
            UPLOAD_JOBS[job_id] = job
    return job


async def _update_job_status(job_id: str, status: str) -> None:
    job = UPLOAD_JOBS.get(job_id)
    if job is not None:
        UPLOAD_JOBS[job_id] = job.model_copy(update={"status": status})

    async with catalog.AsyncSessionLocal() as session:
        row = await session.get(catalog.UploadJob, job_id)
        if row is None:
            return
        row.status = status
        await session.commit()


async def _update_job_status_durable(job_id: str, status: str) -> bool:
    """Publish the cached status only after the database has committed it."""
    async with catalog.AsyncSessionLocal() as session:
        row = await session.get(catalog.UploadJob, job_id, with_for_update=True)
        if row is None:
            raise RuntimeError("upload job disappeared before status update")
        if row.status == "completed":
            return False
        row.status = status
        await session.commit()
    job = UPLOAD_JOBS.get(job_id)
    if job is not None:
        UPLOAD_JOBS[job_id] = job.model_copy(update={"status": status})
    return True


def _cache_committed_job_status(job_id: str, status: str) -> None:
    job = UPLOAD_JOBS.get(job_id)
    if job is not None:
        UPLOAD_JOBS[job_id] = job.model_copy(update={"status": status})


def _coerce_int(value: object | None, default: int = 0) -> int:
    try:
        if value is None:
            return default
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed


def _coerce_optional_int(value: object | None) -> int | None:
    try:
        if value is None:
            return None
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


async def _require_mod_access(request: Request, mod_id: int) -> None:
    await tools.access_mods(request=request, mods_ids=[mod_id], edit=True)


def _validate_mod_archive_mode(
    request: Request,
    *,
    mod: catalog.Mod,
    mode: str,
) -> None:
    condition = int(getattr(mod, "condition", 0) or 0)
    if mode == "create" and condition == 0:
        raise standarts.PreconditionFailedError(
            detail="Create mode is allowed only for draft mods.",
            instance=str(request.url),
            code="MOD_UPLOAD_MODE_MISMATCH",
            context={"mode": mode, "condition": condition, "expected_condition": "draft"},
        )
    if mode == "replace" and condition != 0:
        raise standarts.PreconditionFailedError(
            detail="Replace mode is allowed only for published mods.",
            instance=str(request.url),
            code="MOD_UPLOAD_MODE_MISMATCH",
            context={
                "mode": mode,
                "condition": condition,
                "expected_condition": "published",
            },
        )


async def _require_profile_avatar_access(request: Request, profile_id: int) -> None:
    access_result = await tools.access_profile(request=request, profile_id=profile_id)
    if not access_result.authenticated:
        raise standarts.UnauthorizedError(instance=str(request.url))
    if not access_result.edit.avatar.value:
        raise standarts.ForbiddenError(
            detail=access_result.edit.avatar.reason,
            instance=str(request.url),
            context={"reason_code": access_result.edit.avatar.reason_code},
        )


async def _require_upload_access(request: Request, job: UploadRead) -> None:
    if job.kind == "mod_archive":
        if job.owner_id is None:
            _raise_not_found(request, "UPLOAD_NOT_FOUND", "Upload not found.")
        await _require_mod_access(request, int(job.owner_id))
        return

    if job.kind == "profile_avatar":
        if job.owner_id is None:
            _raise_not_found(request, "UPLOAD_NOT_FOUND", "Upload not found.")
        await _require_profile_avatar_access(request, int(job.owner_id))
        return

    if job.kind == "resource_image":
        if job.resource_id is None:
            _raise_not_found(request, "UPLOAD_NOT_FOUND", "Upload not found.")

        async with catalog.AsyncSessionLocal() as session:
            resource = await session.get(catalog.Resource, int(job.resource_id))

        if resource is None:
            _raise_not_found(request, "UPLOAD_NOT_FOUND", "Upload not found.")

        await _require_resource_owner_access(
            request,
            str(getattr(resource, "owner_type", "")),
            int(getattr(resource, "owner_id", 0)),
        )
        return

    _unsupported_upload_kind(request)


async def _require_resource_owner_access(
    request: Request,
    owner_type: str,
    owner_id: int,
) -> None:
    if owner_type == "mods":
        await tools.access_mods(request=request, mods_ids=[owner_id], edit=True)
        return
    if owner_type == "modpacks":
        await tools.access_modpacks(request=request, modpack_ids=[owner_id], edit=True)
        return
    if owner_type == "games":
        access_result = await tools.access_game_action(request=request, game_id=owner_id)
        tools.require_access_right(request, access_result, access_result.edit.screenshots)
        return
    raise standarts.UnsupportedOwnerTypeError(instance=str(request.url))


def _invalid_upload_payload(request: Request) -> None:
    _raise_bad_request(request, "Invalid upload payload.", code="INVALID_UPLOAD_PAYLOAD")


def _unsupported_upload_kind(request: Request) -> None:
    _raise_bad_request(request, "Unsupported upload kind.", code="UNSUPPORTED_UPLOAD_KIND")


def _completion_bearer_token(authorization: str | None) -> str:
    if not authorization:
        return ""
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer":
        return ""
    return token.strip()


def _job_id_from_payload(request: Request, payload: dict[str, object]) -> str:
    token_job_id = str(payload.get("job_id") or "")
    query_job_id = request.query_params.get("job_id") or ""
    if query_job_id and token_job_id and query_job_id != token_job_id:
        raise standarts.ForbiddenError(instance=str(request.url))
    return query_job_id or token_job_id


async def _handle_archive_completion(
    request: Request,
    payload: dict[str, object],
    job_id: str,
) -> Response:
    mod_id = _coerce_int(payload.get("mod_id"), default=-1)
    if mod_id <= 0:
        _invalid_upload_payload(request)

    status = str(payload.get("status") or "").strip().lower()
    if status != "success":
        logger.warning("transfer failed job_id=%s status=%s", job_id, status or "-")
        if not await _update_job_status_durable(job_id, "failed"):
            return Response(status_code=200)
        return Response(status_code=202, content="Transfer failed")

    pack_format = str(payload.get("pack_format") or "").strip()
    mode = str(payload.get("mode") or "").strip().lower()
    if mode not in VALID_UPLOAD_MODES or pack_format != "zip":
        _invalid_upload_payload(request)
    update_only = mode == "replace"
    destination_path = f"mods/{mod_id}/main.{pack_format}"

    async with catalog.AsyncSessionLocal() as session:
        # Keep the job stable through the corresponding mod check. A
        # different callback may otherwise finish between the two reads.
        upload_row = await session.get(catalog.UploadJob, job_id, with_for_update=True)
        if upload_row is None:
            raise RuntimeError("upload job disappeared during finalization")
        if upload_row.status == "completed":
            _cache_committed_job_status(job_id, "completed")
            return Response(status_code=200)
        if upload_row.status != "created":
            return Response(status_code=409)
        if upload_row.kind != "mod_archive" or upload_row.owner_type != "mod" or upload_row.owner_id != mod_id or upload_row.mode != mode:
            return Response(status_code=409)
        mod = await session.get(catalog.Mod, mod_id, with_for_update=True)
        if mod is None:
            raise standarts.NotFoundError(
                detail="Mod not found",
                instance=str(request.url),
            )
        _validate_mod_archive_mode(request, mod=mod, mode=mode)
        mod_source = str(getattr(mod, "source", "local") or "local")
        mod_source_id = stringify_source_id(getattr(mod, "source_id", None))
        mod_game = getattr(mod, "game", None)

    try:
        move_code, move_payload, move_ok = await tools.storage_job_move(
            job_id=job_id,
            type="archive",
            path=destination_path,
        )
    except Exception:
        logger.exception("transfer move exception job_id=%s mod_id=%s", job_id, mod_id)
        # The queued move may have committed even if the response was lost.
        return _retry_callback()

    if move_code == 202:
        # Storage accepted the move into its single-writer queue; a retry of
        # the same callback reconciles the eventual durable outcome.
        return _retry_callback()

    if not move_ok:
        logger.warning(
            "transfer move failed job_id=%s status=%s body=%s",
            job_id,
            move_code,
            move_payload,
        )
        if move_code == 409:
            if not await _update_job_status_durable(job_id, "failed"):
                return Response(status_code=200)
            return Response(status_code=202, content="Transfer move conflict")
        # A temporary Storage or proxy failure does not establish that the
        # queued move failed. Retry with the same stable request ID.
        return _retry_callback()

    direct_size = _coerce_optional_int(
        move_payload.get("direct_bytes") if isinstance(move_payload, dict) else None
    )
    torrent_size = _coerce_optional_int(
        move_payload.get("torrent_bytes") if isinstance(move_payload, dict) else None
    )
    unpacked_size_value = _coerce_optional_int(
        move_payload.get("unpacked_bytes") if isinstance(move_payload, dict) else None
    )
    if (direct_size is None or direct_size == 0 or torrent_size is None
            or torrent_size > direct_size or unpacked_size_value is None):
        logger.warning("archive move returned invalid sizes job_id=%s", job_id)
        return _retry_callback()

    async with catalog.AsyncSessionLocal() as session:
        # Lock and modify the job in the same transaction as the catalog;
        # the preflight session is closed before the Storage request.
        upload_row = await session.get(catalog.UploadJob, job_id, with_for_update=True)
        if upload_row is None:
            raise RuntimeError("upload job disappeared during finalization")
        if upload_row.status == "completed":
            _cache_committed_job_status(job_id, "completed")
            return Response(status_code=200)
        if upload_row.status != "created":
            return Response(status_code=409)
        if upload_row.kind != "mod_archive" or upload_row.owner_type != "mod" or upload_row.owner_id != mod_id or upload_row.mode != mode:
            return Response(status_code=409)
        mod = await session.get(catalog.Mod, mod_id, with_for_update=True)
        if mod is None:
            raise standarts.NotFoundError(
                detail="Mod not found",
                instance=str(request.url),
            )
        _validate_mod_archive_mode(request, mod=mod, mode=mode)
        mod_name = str(getattr(mod, "name", "") or "")
        mod_description = getattr(mod, "description", None)
        mod_public = int(getattr(mod, "public", 0) or 0)

        if update_only:
            update_values: dict[str, object] = {
                "size_direct": direct_size,
                "size_torrent": torrent_size,
                "date_update_file": datetime.datetime.now(),
            }
            if unpacked_size_value is not None:
                update_values["size_unpacked"] = unpacked_size_value
            await session.execute(
                update(catalog.Mod).where(catalog.Mod.id == mod_id).values(**update_values)
            )
            upload_row.status = "completed"
            await mod_events.enqueue_mod_event(
                session,
                mod_events.MOD_EVENT_CHANGED,
                mod_id,
                mod_name,
                mod_description,
                mod_public,
            )
            await session.commit()
            _cache_committed_job_status(job_id, "completed")
            return Response(status_code=200)

        if mod_source != "local" and mod_source_id is not None:
            source_conflict = await session.scalar(
                select(catalog.Mod.id).where(
                    catalog.Mod.id != mod_id,
                    catalog.Mod.condition == 0,
                    catalog.Mod.source == mod_source,
                    catalog.Mod.source_id == mod_source_id,
                )
            )
            if source_conflict:
                logger.warning(
                    "transfer finalize conflict job_id=%s mod_id=%s source=%s source_id=%s conflict_mod_id=%s",
                    job_id,
                    mod_id,
                    mod_source,
                    mod_source_id,
                    source_conflict,
                )
                if not await tools.storage_file_delete(type="archive", path=destination_path):
                    logger.warning(
                        "transfer finalize conflict cleanup failed job_id=%s path=%s",
                        job_id,
                        destination_path,
                    )
                await session.execute(
                    delete(catalog.mods_dependencies).where(
                        (catalog.mods_dependencies.c.mod_id == mod_id)
                        | (catalog.mods_dependencies.c.dependence == mod_id)
                    )
                )
                await session.execute(
                    delete(catalog.mods_conflicts).where(
                        (catalog.mods_conflicts.c.mod_id == mod_id)
                        | (catalog.mods_conflicts.c.conflict == mod_id)
                    )
                )
                await session.execute(
                    delete(catalog.mods_tags).where(catalog.mods_tags.c.mod_id == mod_id)
                )
                await session.execute(delete(catalog.Mod).where(catalog.Mod.id == mod_id))
                await session.commit()

                async with account.AsyncSessionLocal() as asession:
                    await asession.execute(
                        delete(account.mod_and_author).where(
                            account.mod_and_author.c.mod_id == mod_id
                        )
                    )
                    await asession.commit()

                await _update_job_status(job_id, "failed")
                raise standarts.PreconditionFailedError(
                    detail="Такая source-связка уже существует!",
                    instance=str(request.url),
                )

        update_values = {
            "condition": 0,
            "size_direct": direct_size,
            "size_torrent": torrent_size,
        }
        if unpacked_size_value is not None:
            update_values["size_unpacked"] = unpacked_size_value
        await session.execute(
            update(catalog.Mod).where(catalog.Mod.id == mod_id).values(**update_values)
        )
        if is_listed(update_values["condition"], mod_public):
            await adjust_author_counts(session, mod_id, 1)
        if mod_game is not None:
            await session.execute(
                update(catalog.Game)
                .where(catalog.Game.id == mod_game)
                .values(
                    {
                        catalog.Game.mods_count: func.coalesce(
                            catalog.Game.mods_count, 0
                        )
                        + 1
                    }
                )
            )
        upload_row.status = "completed"
        await mod_events.enqueue_mod_event(
            session,
            mod_events.MOD_EVENT_ADDED,
            mod_id,
            mod_name,
            mod_description,
            mod_public,
        )
        await session.commit()
        _cache_committed_job_status(job_id, "completed")

    return Response(status_code=200)


async def _handle_dedup_image_completion(
    request: Request,
    payload: dict[str, object],
    job_id: str,
) -> Response:
    """Reconcile queued image promotion without exposing an uncommitted file."""
    action = str(payload.get("callback_action") or "")
    storage_type = str(payload.get("storage_type") or "")
    target_path = str(payload.get("target_path") or "")
    context = payload.get("callback_context")
    if not isinstance(context, dict) or (storage_type, action) not in {
        ("avatar", "avatar_set"),
        ("resource", "resource_add"),
        ("resource", "resource_edit"),
    }:
        _invalid_upload_payload(request)
    user_id = _coerce_int(context.get("user_id"), 0)
    resource_id = _coerce_int(context.get("resource_id"), 0)
    mode = "create" if action == "resource_add" else "replace"

    async def fail_locked(session, row):
        row.status = "failed"
        await session.commit()
        _cache_committed_job_status(job_id, "failed")
        return Response(status_code=202)

    async with catalog.AsyncSessionLocal() as session:
        row = await session.get(catalog.UploadJob, job_id, with_for_update=True)
        if row is None:
            raise RuntimeError("image upload job disappeared")
        if row.status == "completed":
            _cache_committed_job_status(job_id, "completed")
            return Response(status_code=200)
        if row.status != "created":
            return Response(status_code=409)
        if action == "avatar_set":
            if (
                user_id <= 0
                or row.kind != "profile_avatar"
                or row.owner_type != "profile"
                or row.owner_id != user_id
                or target_path != f"{user_id}.webp"
            ):
                return Response(status_code=409)
        else:
            if (
                row.kind != "resource_image"
                or row.owner_type != "resource"
                or row.resource_id != resource_id
                or row.mode != mode
            ):
                return Response(status_code=409)
            resource = await session.get(
                catalog.Resource, resource_id, with_for_update=True
            )
            if resource is None or row.owner_id != resource.owner_id:
                return await fail_locked(session, row)
            if (
                target_path
                != f"{resource.owner_type}/{resource.owner_id}/{resource_id}.webp"
            ):
                return Response(status_code=409)
        if str(payload.get("status") or "").lower() != "success":
            if action == "resource_add" and not resource.url:
                await session.delete(resource)
            row.status = "failed"
            await session.commit()
            _cache_committed_job_status(job_id, "failed")
            return Response(status_code=202)

    try:
        move_code, move_payload, move_ok = await tools.storage_job_move(
            job_id=job_id, type=storage_type, path=target_path
        )
    except Exception:
        logger.exception("image move response lost job_id=%s", job_id)
        return _retry_callback()
    if not move_ok:
        if move_code == 409:
            # Reuse the locked failure path so an uncommitted resource stub
            # is removed together with the failed upload status.
            return await _handle_dedup_image_completion(
                request, {**payload, "status": "failed"}, job_id
            )
        return _retry_callback()
    size = _coerce_optional_int(
        move_payload.get("final_bytes") if isinstance(move_payload, dict) else None
    )
    if size is None or size <= 0:
        return _retry_callback()

    async with catalog.AsyncSessionLocal() as session:
        row = await session.get(catalog.UploadJob, job_id, with_for_update=True)
        if row is None:
            raise RuntimeError("image upload job disappeared")
        if row.status == "completed":
            return Response(status_code=200)
        if row.status != "created":
            return Response(status_code=409)
        if action == "avatar_set":
            async with account.AsyncSessionLocal() as asession:
                user = await asession.get(
                    account.Account, user_id, with_for_update=True
                )
                if user is None or not user.username:
                    return await fail_locked(session, row)
                user.avatar_url = "local.webp"
                await asession.commit()
        else:
            resource = await session.get(
                catalog.Resource, resource_id, with_for_update=True
            )
            if (
                row.kind != "resource_image"
                or row.resource_id != resource_id
                or row.mode != mode
            ):
                return Response(status_code=409)
            if resource is None or row.owner_id != resource.owner_id:
                return await fail_locked(session, row)
            if (
                target_path
                != f"{resource.owner_type}/{resource.owner_id}/{resource_id}.webp"
            ):
                return Response(status_code=409)
            resource.url = f"local/{target_path}"
            resource.date_event = datetime.datetime.now()
            resource.size = size
            sort_order = _coerce_optional_int(payload.get("resource_sort_order"))
            if sort_order is not None:
                resource.sort_order = sort_order
        row.status = "completed"
        await session.commit()
    _cache_committed_job_status(job_id, "completed")
    return Response(status_code=200)


@router.post(
    "/uploads",
    tags=["Upload"],
    summary="Create upload job",
    description=(
        "Creates a temporary upload job and returns Storage transfer URLs.\n\n"
        "Supported kinds:\n"
        "- `mod_archive`\n"
        "- `resource_image`\n"
        "- `profile_avatar`\n\n"
        "Supported modes:\n"
        "- `create`\n"
        "- `replace`\n\n"
        "When `kind=resource_image`, set `resource_sort_order` to control the final resource order."
    ),
    status_code=201,
    response_model=UploadRead,
    response_model_exclude_none=True,
    response_description="Created upload job with Storage URLs.",
    responses={
        400: UPLOAD_BAD_REQUEST_RESPONSE,
        404: UPLOAD_REFERENCE_NOT_FOUND_RESPONSE,
    },
)
async def create_upload(response: Response, request: Request, payload: UploadCreate) -> UploadRead:
    if not getattr(config, "TRANSFER_JWT_SECRET", ""):
        raise standarts.InternalServerError(
            detail="JWT secret missing.",
            instance=str(request.url),
            code="STORAGE_UNAVAILABLE",
        )

    kind = (payload.kind or "").strip().lower()
    mode = (payload.mode or "").strip().lower()
    if kind not in VALID_UPLOAD_KINDS:
        _unsupported_upload_kind(request)
    if mode not in VALID_UPLOAD_MODES:
        _invalid_upload_payload(request)
    if kind != "resource_image" and payload.resource_sort_order is not None:
        _invalid_upload_payload(request)
    if kind == "mod_archive" and payload.format not in (None, "zip"):
        _invalid_upload_payload(request)

    job_id = uuid.uuid4().hex
    _trace_upload(job_id)
    ttl_seconds = config.transfer_jwt_ttl_seconds()
    expires_at = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(
        seconds=ttl_seconds
    )

    response.headers["Location"] = f"/uploads/{job_id}"

    if kind == "mod_archive":
        if payload.owner_type != "mod" or payload.owner_id is None:
            _invalid_upload_payload(request)
        await _require_mod_access(request, payload.owner_id)

        async with catalog.AsyncSessionLocal() as session:
            mod = await session.get(catalog.Mod, payload.owner_id, with_for_update=True)
            if mod is None:
                _raise_not_found(request, "MOD_NOT_FOUND", "Mod not found.")
            _validate_mod_archive_mode(request, mod=mod, mode=mode)

        token = tools.create_transfer_jwt(
            {
                **_transfer_payload(job_id),
                "transfer_kind": "archive",
                "mod_id": payload.owner_id,
                "pack_format": payload.format or "zip",
                "update_only": mode == "replace",
                "mode": mode,
            },
            audience="storage",
            ttl_seconds=ttl_seconds,
        )
        if not token:
            raise standarts.InternalServerError(
                detail="JWT secret missing.",
                instance=str(request.url),
                code="STORAGE_UNAVAILABLE",
            )

        transfer_url, ws_url = _make_transfer_urls(job_id, token)
        job = UploadRead(
            id=job_id,
            kind=kind,
            status="created",
            transfer_url=transfer_url,
            ws_url=ws_url,
            expires_at=expires_at,
            owner_type=payload.owner_type,
            owner_id=payload.owner_id,
            mode=mode,
        )
        async with catalog.AsyncSessionLocal() as session:
            session.add(_upload_row(job))
            await session.commit()
        return _store_job(job)

    if kind == "resource_image":
        if payload.owner_type != "resource":
            _invalid_upload_payload(request)

        if mode == "create":
            if payload.resource_owner_type is None or payload.resource_owner_id is None:
                _invalid_upload_payload(request)
            if payload.resource_owner_type not in VALID_RESOURCE_OWNER_TYPES:
                raise standarts.UnsupportedOwnerTypeError(instance=str(request.url))
            if payload.resource_type is None:
                _invalid_upload_payload(request)
            await _require_resource_owner_access(
                request,
                payload.resource_owner_type,
                payload.resource_owner_id,
            )

            async with catalog.AsyncSessionLocal() as session:
                if payload.resource_owner_type == "games":
                    from open_workshop_manager.games.deletion import require_active_game
                    await require_active_game(session, payload.resource_owner_id, request)
                resource = catalog.Resource(
                    type=payload.resource_type,
                    url="",
                    size=None,
                    date_event=datetime.datetime.now(),
                    sort_order=(
                        payload.resource_sort_order if payload.resource_sort_order is not None else 0
                    ),
                    owner_type=payload.resource_owner_type,
                    owner_id=payload.resource_owner_id,
                )
                session.add(resource)
                await session.flush()
                token = tools.create_transfer_jwt(
                    {
                        **_transfer_payload(job_id),
                        "transfer_kind": "img",
                        "storage_type": "resource",
                        "file_kind": "img",
                        "callback_action": "resource_add",
                        "callback_context": {"resource_id": resource.id},
                        "resource_sort_order": payload.resource_sort_order,
                        "target_path": f"{payload.resource_owner_type}/{payload.resource_owner_id}/{resource.id}.webp",
                    },
                    audience="storage",
                    ttl_seconds=ttl_seconds,
                )
                if not token:
                    await session.rollback()
                    raise standarts.InternalServerError(
                        detail="JWT secret missing.",
                        instance=str(request.url),
                        code="STORAGE_UNAVAILABLE",
                    )

                transfer_url, ws_url = _make_transfer_urls(job_id, token)
                job = UploadRead(
                    id=job_id,
                    kind=kind,
                    status="created",
                    transfer_url=transfer_url,
                    ws_url=ws_url,
                    expires_at=expires_at,
                    owner_type=payload.owner_type,
                    owner_id=payload.resource_owner_id,
                    mode=mode,
                    resource_id=resource.id,
                )
                session.add(_upload_row(job))
                await session.commit()
            return _store_job(job)

        if payload.owner_id is None:
            _invalid_upload_payload(request)

        async with catalog.AsyncSessionLocal() as session:
            resource = await session.get(catalog.Resource, payload.owner_id)
            if resource is None:
                _raise_not_found(request, "RESOURCE_NOT_FOUND", "Resource not found.")

            if payload.resource_owner_type is not None and payload.resource_owner_type != resource.owner_type:
                _invalid_upload_payload(request)
            if (
                payload.resource_owner_id is not None
                and int(payload.resource_owner_id) != int(resource.owner_id)
            ):
                _invalid_upload_payload(request)

            await _require_resource_owner_access(
                request,
                str(resource.owner_type),
                int(resource.owner_id),
            )
            if resource.owner_type == "games":
                from open_workshop_manager.games.deletion import require_active_game
                await require_active_game(session, resource.owner_id, request)

            if payload.resource_type is not None:
                resource.type = payload.resource_type

            target_owner_type = str(resource.owner_type)
            target_owner_id = int(resource.owner_id)
            resource_id = int(resource.id)

            token = tools.create_transfer_jwt(
                {
                    **_transfer_payload(job_id),
                    "transfer_kind": "img",
                    "storage_type": "resource",
                    "file_kind": "img",
                    "callback_action": "resource_edit",
                    "callback_context": {"resource_id": resource_id},
                    "resource_sort_order": payload.resource_sort_order,
                    "target_path": f"{target_owner_type}/{target_owner_id}/{resource_id}.webp",
                },
                audience="storage",
                ttl_seconds=ttl_seconds,
            )
            if not token:
                await session.rollback()
                raise standarts.InternalServerError(
                    detail="JWT secret missing.",
                    instance=str(request.url),
                    code="STORAGE_UNAVAILABLE",
                )

            transfer_url, ws_url = _make_transfer_urls(job_id, token)
            job = UploadRead(
                id=job_id,
                kind=kind,
                status="created",
                transfer_url=transfer_url,
                ws_url=ws_url,
                expires_at=expires_at,
                owner_type=payload.owner_type,
                owner_id=target_owner_id,
                mode=mode,
                resource_id=resource_id,
            )
            session.add(_upload_row(job))
            await session.commit()
        return _store_job(job)

    if kind == "profile_avatar":
        if payload.owner_type != "profile" or payload.owner_id is None:
            _invalid_upload_payload(request)
        await _require_profile_avatar_access(request, payload.owner_id)

        token = tools.create_transfer_jwt(
            {
                **_transfer_payload(job_id),
                "transfer_kind": "img",
                "storage_type": "avatar",
                "file_kind": "img",
                "callback_action": "avatar_set",
                "callback_context": {"user_id": payload.owner_id},
                "target_path": f"{payload.owner_id}.webp",
            },
            audience="storage",
            ttl_seconds=ttl_seconds,
        )
        if not token:
            raise standarts.InternalServerError(
                detail="JWT secret missing.",
                instance=str(request.url),
                code="STORAGE_UNAVAILABLE",
            )

        transfer_url, ws_url = _make_transfer_urls(job_id, token)
        job = UploadRead(
            id=job_id,
            kind=kind,
            status="created",
            transfer_url=transfer_url,
            ws_url=ws_url,
            expires_at=expires_at,
            owner_type=payload.owner_type,
            owner_id=payload.owner_id,
            mode=mode,
        )
        async with catalog.AsyncSessionLocal() as session:
            owner = await session.get(account.Account, payload.owner_id, with_for_update=True)
            if owner is None or not owner.username:
                raise standarts.ConflictError(
                    detail="Profile is being deleted or no longer exists.",
                    code="PROFILE_UNAVAILABLE", instance=str(request.url),
                )
            session.add(_upload_row(job))
            await session.commit()
        return _store_job(job)

    _unsupported_upload_kind(request)


@router.get(
    "/uploads/{upload_id}",
    tags=["Upload"],
    summary="Get upload status",
    description="Returns the current upload job status and its expiration time.",
    status_code=200,
    response_model=UploadStatusRead,
    response_model_exclude_none=True,
    response_description="Upload job status.",
    responses={404: UPLOAD_NOT_FOUND_RESPONSE},
)
async def get_upload(request: Request, upload_id: str) -> UploadStatusRead:
    # Upload completion can be handled by another worker; a process-local
    # cached snapshot must not make the user poll a stale status indefinitely.
    job = await _load_job(upload_id, fresh=True)
    if job is None:
        _raise_not_found(request, "UPLOAD_NOT_FOUND", "Upload not found.")
    await _require_upload_access(request, job)
    _trace_upload(job.id)
    return UploadStatusRead(status=job.status, expires_at=job.expires_at)


@router.post(
    "/uploads/{upload_id}/credential",
    tags=["Upload"],
    summary="Renew upload credentials",
    response_model=UploadRead,
    response_model_exclude_none=True,
)
async def renew_upload_credential(request: Request, upload_id: str) -> UploadRead:
    """Refresh a queued upload without changing its signed target or queue ID."""
    job = await _load_job(upload_id, fresh=True)
    if job is None or job.kind not in VALID_UPLOAD_KINDS:
        _raise_not_found(request, "UPLOAD_NOT_FOUND", "Upload not found.")
    await _require_upload_access(request, job)
    _trace_upload(job.id)
    if job.status != "created":
        raise standarts.StandardAPIError(
            status_code=409, title="Conflict", detail="Upload is no longer awaiting a file.",
            code="UPLOAD_NOT_PENDING", instance=str(request.url),
        )
    secret = getattr(config, "TRANSFER_JWT_SECRET", None)
    try:
        ttl = config.transfer_jwt_ttl_seconds()
    except ValueError:
        ttl = None
    if not secret or ttl is None:
        raise standarts.InternalServerError(detail="Transfer signing configuration unavailable.", instance=str(request.url), code="STORAGE_UNAVAILABLE")
    try:
        old_tokens = parse_qs(urlsplit(job.transfer_url).query).get("token", [])
        if len(old_tokens) != 1:
            raise ValueError("missing transfer credential")
        old = jwt.decode(old_tokens[0], secret, algorithms=[tools.TRANSFER_JWT_ALG], audience="storage", issuer="manager", options={"verify_exp": False})
        if old.get("job_id") != job.id:
            raise ValueError("credential job mismatch")
        claims = {key: value for key, value in old.items() if key not in {"aud", "iss", "iat", "exp", "nbf"}}
        refreshed = tools.create_transfer_jwt(claims, audience="storage", ttl_seconds=ttl)
        if not refreshed:
            raise ValueError("cannot sign transfer credential")
    except (jwt.PyJWTError, ValueError, TypeError) as exc:
        logger.warning("Cannot renew upload credential job_id=%s: %s", upload_id, type(exc).__name__)
        raise standarts.InternalServerError(detail="Upload credential unavailable.", instance=str(request.url), code="STORAGE_UNAVAILABLE") from exc
    transfer_url, ws_url = _make_transfer_urls(job.id, refreshed)
    expires_at = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=ttl)
    async with catalog.AsyncSessionLocal() as session:
        row = await session.get(catalog.UploadJob, upload_id, with_for_update=True)
        if row is None:
            _raise_not_found(request, "UPLOAD_NOT_FOUND", "Upload not found.")
        if row.status != "created" or row.transfer_url != job.transfer_url:
            raise standarts.StandardAPIError(status_code=409, title="Conflict", detail="Upload changed while renewing.", code="UPLOAD_NOT_PENDING", instance=str(request.url))
        row.expires_at = expires_at
        await session.commit()
    _store_job(job.model_copy(update={"expires_at": expires_at}))
    return job.model_copy(update={"transfer_url": transfer_url, "ws_url": ws_url, "expires_at": expires_at})


@router.post(
    "/internal/storage/transfer-completions",
    tags=["Upload"],
    status_code=200,
    include_in_schema=False,
)
async def storage_transfer_completion(
    request: Request,
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> Response:
    """Completes a transfer job after Storage confirms the upload."""

    token = _completion_bearer_token(authorization)
    if not token:
        raise standarts.UnauthorizedError(instance=str(request.url))

    token_data = tools.decode_transfer_jwt(token, audience="manager")
    if not token_data:
        raise standarts.ForbiddenError(
            detail="Access denied",
            instance=str(request.url),
        )

    if token_data.get("storage_layout") != "dedup-v1":
        raise standarts.ForbiddenError(detail="Unsupported storage format", instance=str(request.url))

    job_id = _job_id_from_payload(request, token_data)
    if not job_id:
        _invalid_upload_payload(request)
    _trace_upload(job_id)

    job = await _load_job(job_id)
    if job is None:
        _raise_not_found(request, "UPLOAD_NOT_FOUND", "Upload not found.")
    # Another Manager worker may have finished the upload while this
    # process still has an older value in its in-memory job cache.
    async with catalog.AsyncSessionLocal() as session:
        upload_row = await session.get(catalog.UploadJob, job_id)
        if upload_row is None:
            _raise_not_found(request, "UPLOAD_NOT_FOUND", "Upload not found.")
        job = job.model_copy(update={"status": upload_row.status})
    if job.status == "completed":
        return Response(status_code=200)
    if job.status == "failed":
        # A retry may follow a lost response after a durable failure.
        return Response(status_code=200)
    if job.status != "created":
        return Response(status_code=409)

    transfer_kind = str(token_data.get("transfer_kind") or "").strip().lower()
    if transfer_kind == "img":
        return await _handle_dedup_image_completion(
            request=request,
            payload=token_data,
            job_id=job_id,
        )
    if transfer_kind != "archive":
        _invalid_upload_payload(request)
    return await _handle_archive_completion(
        request=request,
        payload=token_data,
        job_id=job_id,
    )
