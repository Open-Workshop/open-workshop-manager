"""Unified upload command routes."""

from __future__ import annotations

import asyncio
import datetime
import logging
import uuid
from typing import NoReturn
from urllib.parse import parse_qs, quote, urlsplit

import jwt
from fastapi import APIRouter, Header, Query, Request, Response
from opentelemetry import trace
from pydantic import ValidationError
from sqlalchemy import func, select

from open_workshop_manager import settings as config
from open_workshop_manager import standarts, tools
from open_workshop_manager.api_helpers import make_list_response
from open_workshop_manager.api_models import (
    BuildUploadListResponse,
    BuildUploadRead,
    UploadCreate,
    UploadProgress,
    UploadRead,
    UploadStatusRead,
)
from open_workshop_manager.limits import LIMITS
from open_workshop_manager.mods.build_models import Id
from open_workshop_manager.mods import versions
from open_workshop_manager.mods.filenames import ARCHIVE_FORMATS, archive_format
from open_workshop_manager.mods.file_deletion import archive_kind, lock_resource_owner, retire_file
from open_workshop_manager.sql_logic import sql_account as account
from open_workshop_manager.sql_logic import sql_catalog as catalog

router = APIRouter()
logger = logging.getLogger(__name__)


def _retry_callback(*, pending: bool = False) -> Response:
    # Only a final 200 lets Loader release the source and acknowledge the attempt.
    return Response(
        status_code=202 if pending else 503,
        headers={"Retry-After": str(config.storage_callback_retry_seconds())},
    )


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

UPLOAD_ACCESS_ERRORS = {
    401: standarts.UNAUTHORIZED_RESPONSE_SPEC,
    403: standarts.FORBIDDEN_RESPONSE_SPEC,
    404: UPLOAD_NOT_FOUND_RESPONSE,
}
UPLOAD_COMMAND_ERRORS = {
    **UPLOAD_ACCESS_ERRORS,
    409: standarts.response_spec(
        standarts.build_problem(
            409, title="Conflict", detail="Upload is no longer pending.", code="UPLOAD_NOT_PENDING",
        ),
        "The upload changed or cannot be restarted while active (UPLOAD_NOT_EXPIRED).",
    ),
    503: standarts.response_spec(
        standarts.build_problem(
            503, title="Service Unavailable", detail="Storage unavailable.", code="STORAGE_UNAVAILABLE",
        ),
        "The transfer service could not confirm the requested operation.",
    ),
}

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
REPLACEABLE_BUILD_STATES = ("published", "withdrawn")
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


def _raise_not_found(request: Request, code: str, detail: str) -> NoReturn:
    raise standarts.StandardAPIError(
        status_code=404,
        title="Not Found",
        detail=detail,
        code=code,
        instance=str(request.url),
    )


def _raise_bad_request(
    request: Request, detail: str, code: str = "BAD_REQUEST"
) -> NoReturn:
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


def _archive_job(
    job_id: str, mod_id: int, build_id: int, fmt: str, mode: str,
    ttl_seconds: int, expires_at: datetime.datetime,
) -> UploadRead:
    target = f"mods/{mod_id}/builds/{job_id}"
    token = tools.create_transfer_jwt(
        {
            **_transfer_payload(job_id),
            "transfer_kind": "archive",
            "mod_id": mod_id,
            "build_id": build_id,
            "target_path": target,
            "pack_format": fmt,
        },
        audience="storage",
        ttl_seconds=ttl_seconds,
    )
    if not token:
        raise standarts.InternalServerError(
            code="STORAGE_UNAVAILABLE", detail="Storage signing unavailable."
        )
    transfer_url, ws_url = _make_transfer_urls(job_id, token)
    return UploadRead(
        id=job_id,
        kind="mod_archive",
        status="created",
        transfer_url=transfer_url,
        ws_url=ws_url,
        expires_at=expires_at,
        owner_type="mod",
        owner_id=mod_id,
        mode=mode,
        build_id=build_id,
    )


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
        build_id=job.build_id,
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


async def _record_move_conflict(job_id: str) -> Response:
    """A concurrent callback may already have finalized the same move."""
    async with catalog.AsyncSessionLocal() as session:
        row = await session.get(catalog.UploadJob, job_id, with_for_update=True)
        if row is None:
            raise RuntimeError("upload job disappeared before status update")
        if row.status == "created":
            row.status = "failed"
            await session.commit()
            status = "failed"
        elif row.status in {"completed", "failed"}:
            status = row.status
        else:
            return Response(status_code=409)
    _cache_committed_job_status(job_id, status)
    return Response(status_code=200)


def _cache_committed_job_status(job_id: str, status: str) -> None:
    job = UPLOAD_JOBS.get(job_id)
    if job is not None:
        UPLOAD_JOBS[job_id] = job.model_copy(update={"status": status})


def _coerce_int(value: object | None, default: int = 0) -> int:
    parsed = _coerce_optional_int(value)
    return default if parsed is None else parsed


def _coerce_optional_int(value: object | None) -> int | None:
    if (
        isinstance(value, str)
        and value.isascii()
        and value.isdecimal()
        and len(value) <= 19
    ):
        value = int(value)
    if type(value) is not int or not 0 <= value <= 2**63 - 1:
        return None
    return value


async def _require_mod_access(request: Request, mod_id: int) -> None:
    await versions.require_edit(request, mod_id, "new_version")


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


def _invalid_upload_payload(request: Request) -> NoReturn:
    _raise_bad_request(request, "Invalid upload payload.", code="INVALID_UPLOAD_PAYLOAD")


def _unsupported_upload_kind(request: Request) -> NoReturn:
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
    pack_format = str(payload.get("pack_format") or "").strip()
    if (
        status not in {"success", "failed"}
        or pack_format not in ARCHIVE_FORMATS
    ):
        _invalid_upload_payload(request)
    async with catalog.AsyncSessionLocal() as session:
        # Keep the job stable through the corresponding mod check. A
        # different callback may otherwise finish between the two reads.
        upload_row = await session.get(catalog.UploadJob, job_id, with_for_update=True)
        if upload_row is None:
            raise RuntimeError("upload job disappeared during finalization")
        if upload_row.status in {"completed", "failed"}:
            _cache_committed_job_status(job_id, upload_row.status)
            return Response(status_code=200)
        if upload_row.status != "created":
            return Response(status_code=409)
        mode = upload_row.mode
        if (upload_row.kind != "mod_archive" or upload_row.owner_type != "mod"
                or upload_row.owner_id != mod_id or mode not in {"create", "replace"}):
            return Response(status_code=409)
        if (not upload_row.build_id or _coerce_optional_int(payload.get("build_id")) != upload_row.build_id
                or upload_row.pack_format != pack_format):
            return Response(status_code=409)
        if status != "success":
            upload_row.status = "failed"
            await session.commit()
            _cache_committed_job_status(job_id, "failed")
            return Response(status_code=200)
        destination_path = f"mods/{mod_id}/builds/{job_id}"

    try:
        move_code, move_payload, move_ok = await tools.storage_job_move(
            job_id=job_id,
            type=archive_kind(pack_format),
            path=destination_path,
        )
    except Exception:
        logger.exception("transfer move exception job_id=%s mod_id=%s", job_id, mod_id)
        # The queued move may have committed even if the response was lost.
        return _retry_callback()

    if move_code == 202:
        return _retry_callback(pending=True)

    if not move_ok:
        logger.warning(
            "transfer move failed job_id=%s status=%s body=%s",
            job_id,
            move_code,
            move_payload,
        )
        if move_code == 409:
            return await _record_move_conflict(job_id)
        # A temporary Storage or proxy failure does not establish that the
        # queued move failed. Retry with the same stable request ID.
        return _retry_callback()

    if not isinstance(move_payload, dict):
        return _retry_callback()
    direct_size = _coerce_optional_int(move_payload.get("direct_bytes"))
    torrent_size = _coerce_optional_int(move_payload.get("torrent_bytes"))
    unpacked_size_value = _coerce_optional_int(move_payload.get("unpacked_bytes"))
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
        if upload_row.status in {"completed", "failed"}:
            _cache_committed_job_status(job_id, upload_row.status)
            return Response(status_code=200)
        if upload_row.status != "created":
            return Response(status_code=409)
        if upload_row.kind != "mod_archive" or upload_row.owner_type != "mod" or upload_row.owner_id != mod_id or upload_row.mode != mode:
            return Response(status_code=409)
        digest = move_payload.get("content_hash")
        if (not isinstance(digest, str) or not digest.strip() or len(digest) > 128
                or move_payload.get("final_path") != f"{archive_kind(pack_format)}/{destination_path}"):
            return _retry_callback()
        mod = await session.get(catalog.Mod, mod_id, with_for_update=True)
        build = await session.get(catalog.ModBuild, upload_row.build_id, with_for_update=True)
        if (not mod or not build or build.mod_id != mod_id
                or (mode == "create" and (build.status != "staging" or build.file_ref != destination_path))
                or (mode == "replace" and (build.status not in REPLACEABLE_BUILD_STATES or build.file_ref != upload_row.previous_ref))):
            # The original file is no longer current. Retire only our private object.
            retire_file(session, destination_path, pack_format)
            upload_row.status = "failed"
            await session.commit()
            _cache_committed_job_status(job_id, "failed")
            return Response(status_code=200)
        if mode == "replace":
            retire_file(session, build.file_ref, build.pack_format)
            build.file_ref = destination_path
            build.filename = upload_row.filename
            build.pack_format = pack_format
            build.file_replaced_at = datetime.datetime.now()
        else:
            build.status = "draft"
        build.content_hash = digest
        build.size_direct = direct_size
        build.size_torrent = torrent_size
        build.size_unpacked = unpacked_size_value
        if mode == "replace" and build.status == "published":
            await versions.refresh_card(session, mod)
        upload_row.status = "completed"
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
        return Response(status_code=200)

    async with catalog.AsyncSessionLocal() as session:
        row = await session.get(catalog.UploadJob, job_id, with_for_update=True)
        if row is None:
            raise RuntimeError("image upload job disappeared")
        if row.status in {"completed", "failed"}:
            _cache_committed_job_status(job_id, row.status)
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
            if action == "resource_add" and resource is not None and not resource.url:
                await session.delete(resource)
            row.status = "failed"
            await session.commit()
            _cache_committed_job_status(job_id, "failed")
            return Response(status_code=200)

    try:
        move_code, move_payload, move_ok = await tools.storage_job_move(
            job_id=job_id, type=storage_type, path=target_path
        )
    except Exception:
        logger.exception("image move response lost job_id=%s", job_id)
        return _retry_callback()
    if move_code == 202:
        return _retry_callback(pending=True)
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
        if row.status in {"completed", "failed"}:
            _cache_committed_job_status(job_id, row.status)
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
        "- `mod_archive` requires a filename matching the archive format, request_id and either mode=create with version_id or mode=replace with build_id. Replacing a published or withdrawn build keeps its publication status.\n"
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

    kind = payload.kind
    mode = payload.mode
    if kind not in VALID_UPLOAD_KINDS:
        _unsupported_upload_kind(request)
    if mode not in VALID_UPLOAD_MODES:
        _invalid_upload_payload(request)
    if kind != "resource_image" and payload.resource_sort_order is not None:
        _invalid_upload_payload(request)
    if kind != "mod_archive" and any(
        v is not None
        for v in (
            payload.version_id,
            payload.build_id,
            payload.request_id,
            payload.filename,
        )
    ):
        _invalid_upload_payload(request)
    if kind == "mod_archive" and payload.format is not None and payload.format not in ARCHIVE_FORMATS:
        _invalid_upload_payload(request)

    job_id = uuid.uuid4().hex
    _trace_upload(job_id)
    ttl_seconds = config.transfer_jwt_ttl_seconds()
    expires_at = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(
        seconds=ttl_seconds
    )

    response.headers["Location"] = f"/uploads/{job_id}"

    if kind == "mod_archive":
        if (
            payload.owner_type != "mod"
            or not payload.owner_id
            or (mode == "create" and (not payload.version_id or payload.build_id))
            or (mode == "replace" and (not payload.build_id or payload.version_id))
            or not payload.request_id
            or not payload.filename
            or archive_format(payload.filename) != (payload.format or "zip")
        ):
            _invalid_upload_payload(request)
        await _require_mod_access(request, payload.owner_id)
        async with catalog.AsyncSessionLocal() as session:
            mod = await versions.lock_mod(session, payload.owner_id)
            fmt = payload.format or "zip"
            target = f"mods/{mod.id}/builds/{job_id}"
            original = await session.scalar(
                select(catalog.UploadJob).where(
                    catalog.UploadJob.owner_type == "mod",
                    catalog.UploadJob.owner_id == mod.id,
                    catalog.UploadJob.request_id == payload.request_id,
                )
            )
            if original:
                build = await versions.owned(session, catalog.ModBuild, original.build_id, mod.id)
                if (original.mode != mode or original.filename != payload.filename
                        or original.pack_format != fmt
                        or (mode == "create" and build.version_id != payload.version_id)
                        or (mode == "replace" and build.id != payload.build_id)):
                    versions.invalid("Request key already in use.")
                response.headers["Location"] = f"/uploads/{original.id}"
                return UploadRead.model_validate(original)
            if mode == "replace":
                build = await versions.owned(session, catalog.ModBuild, payload.build_id, mod.id)
                if build.status not in REPLACEABLE_BUILD_STATES:
                    versions.invalid("Only a published or withdrawn build can be replaced.")
            else:
                version = await versions.owned(session, catalog.ModVersion, payload.version_id, mod.id)
                if version.status == "withdrawn":
                    versions.invalid("Version withdrawn.")
                if await session.scalar(select(catalog.ModBuild.id).where(
                    catalog.ModBuild.mod_id == mod.id, catalog.ModBuild.request_id == payload.request_id
                )):
                    versions.invalid("Upload expired.", "UPLOAD_EXPIRED")
                build = catalog.ModBuild(
                    version_id=version.id, mod_id=mod.id, game_id=mod.game,
                    request_id=payload.request_id, job_id=job_id, filename=payload.filename,
                    pack_format=fmt, file_ref=target,
                )
                session.add(build)
                await session.flush()
            job = _archive_job(job_id, mod.id, build.id, fmt, mode, ttl_seconds, expires_at)
            row = _upload_row(job)
            row.request_id = payload.request_id
            row.pack_format = fmt
            row.filename = payload.filename
            row.previous_ref = build.file_ref if mode == "replace" else None
            session.add(row)
            await session.commit()
        return _store_job(job)

    if kind == "resource_image":
        resource: catalog.Resource | None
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
                if payload.resource_owner_type == "mods":
                    await lock_resource_owner(session, payload.resource_owner_id)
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
            if resource.owner_type == "mods":
                await lock_resource_owner(session, resource.owner_id)
                if (
                    await session.get(
                        catalog.Resource, payload.owner_id, with_for_update=True
                    )
                    is None
                ):
                    _raise_not_found(
                        request, "RESOURCE_NOT_FOUND", "Resource not found."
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


async def _progress(job_id: str) -> UploadProgress:
    data = await tools.storage_upload_progress(job_id)
    if data is not None:
        try:
            return UploadProgress.model_validate(data, strict=True)
        except ValidationError:
            logger.warning("Invalid Storage progress job_id=%s", job_id)
    return UploadProgress(state="unavailable", bytes=0)


def _storage_unavailable(request: Request) -> NoReturn:
    raise standarts.StandardAPIError(
        status_code=503, title="Service Unavailable", detail="Storage unavailable.",
        code="STORAGE_UNAVAILABLE", instance=str(request.url),
    )


@router.get(
    "/mods/{mod_id}/uploads",
    tags=["Upload"],
    summary="List pending build uploads for the mod editor",
    description="Includes replacements. Only editors with version access may read progress. "
    "Reading never renews a transfer or returns transfer credentials.",
    response_model=BuildUploadListResponse,
    response_model_exclude_none=True,
    responses=UPLOAD_ACCESS_ERRORS,
)
async def build_uploads(
    request: Request,
    response: Response,
    mod_id: Id,
    page: int = Query(0, ge=0, description="Zero-based page index."),
    page_size: int = Query(LIMITS.page.default, ge=LIMITS.page.min, le=LIMITS.page.max),
):
    await _require_mod_access(request, mod_id)
    response.headers["Cache-Control"] = "private, no-store"
    job, build = catalog.UploadJob, catalog.ModBuild
    async with catalog.AsyncSessionLocal() as session:
        query = (
            select(job.id, job.build_id, job.mode, job.filename, job.status)
            .join(build, build.id == job.build_id)
            .where(
                job.owner_id == mod_id, job.owner_type == "mod",
                job.kind == "mod_archive", build.mod_id == mod_id,
                (
                    (job.mode == "create") & (build.status == "staging")
                    & (build.job_id == job.id) & job.status.in_(("created", "failed", "expired"))
                ) | (
                    (job.mode == "replace") & build.status.in_(REPLACEABLE_BUILD_STATES)
                    & (job.previous_ref == build.file_ref) & (job.status == "created")
                ),
            )
        )
        total = await session.scalar(select(func.count()).select_from(query.subquery())) or 0
        result = await session.execute(query.order_by(job.id).offset(page * page_size).limit(page_size))
        rows = result.all()

    async def describe(row) -> BuildUploadRead:
        progress = (
            UploadProgress(state=row.status, bytes=0)
            if row.status in ("expired", "failed")
            else await _progress(row.id)
        )
        return BuildUploadRead(
            id=row.id, build_id=row.build_id, mode=row.mode, filename=row.filename,
            **progress.model_dump(),
        )

    uploads = []
    for i in range(0, len(rows), 4):
        uploads.extend(await asyncio.gather(*(describe(row) for row in rows[i:i + 4])))
    return make_list_response(uploads, page=page, page_size=page_size, total=total)


async def _pending_archive(request: Request, upload_id: str) -> UploadRead:
    job = await _load_job(upload_id, fresh=True)
    if not job or job.kind != "mod_archive" or not job.owner_id:
        _raise_not_found(request, "UPLOAD_NOT_FOUND", "Upload not found.")
    await _require_mod_access(request, job.owner_id)
    return job


async def _lock_pending_archive(request: Request, session, job: UploadRead):
    row = await session.get(catalog.UploadJob, job.id, with_for_update=True)
    if (not row or row.status not in ("created", "expired", "failed")
            or row.kind != "mod_archive" or row.owner_type != "mod" or row.owner_id != job.owner_id
            or not row.build_id or row.build_id != job.build_id):
        raise standarts.ConflictError(
            detail="Upload changed.", code="UPLOAD_NOT_PENDING", instance=str(request.url),
        )
    build = await session.get(catalog.ModBuild, row.build_id, with_for_update=True)
    if not build or build.mod_id != job.owner_id or not (
        (row.mode == "create" and build.status == "staging" and build.job_id == row.id)
        or (row.mode == "replace" and build.status in REPLACEABLE_BUILD_STATES and build.file_ref == row.previous_ref)
    ):
        raise standarts.ConflictError(
            detail="Build changed.", code="UPLOAD_NOT_PENDING", instance=str(request.url),
        )
    return row, build


@router.delete(
    "/uploads/{upload_id}",
    tags=["Upload"],
    status_code=204,
    summary="Cancel an unfinished archive upload",
    responses=UPLOAD_COMMAND_ERRORS,
)
async def cancel_archive(request: Request, upload_id: str) -> Response:
    """Discard a staging build or cancel a replacement without changing the original file or publication status.

    Active receivers and files already accepted for processing cannot be canceled.
    """
    job = await _pending_archive(request, upload_id)
    async with catalog.AsyncSessionLocal() as session:
        row, build = await _lock_pending_archive(request, session, job)
        if row.status == "created":
            canceled = await tools.storage_cancel_upload(row.id)
            if canceled is None:
                _storage_unavailable(request)
            if not canceled:
                raise standarts.ConflictError(
                    detail="Upload is active or already accepted.", code="UPLOAD_NOT_PENDING",
                    instance=str(request.url),
                )
        if row.mode == "create":
            await session.delete(build)
        await session.delete(row)
        await session.commit()
    UPLOAD_JOBS.pop(upload_id, None)
    return Response(status_code=204)


@router.post(
    "/uploads/{upload_id}/restart",
    tags=["Upload"],
    summary="Restart an expired or failed transfer on the same build",
    response_model=UploadRead,
    response_model_exclude_none=True,
    responses=UPLOAD_COMMAND_ERRORS,
)
async def restart_archive(request: Request, upload_id: str) -> UploadRead:
    """Restart a released transfer without losing the build's tags or rules.

    Loader must have retired the ticket or reported a terminal failure.
    """
    job = await _pending_archive(request, upload_id)
    async with catalog.AsyncSessionLocal() as session:
        row, build = await _lock_pending_archive(request, session, job)
        if row.status == "created":
            progress = await _progress(row.id)
            if progress.state == "unavailable":
                _storage_unavailable(request)
            if progress.state != "expired":
                raise standarts.ConflictError(
                    detail="Upload is not expired.", code="UPLOAD_NOT_EXPIRED", instance=str(request.url),
                )
            if not await tools.storage_retire_abandoned_job(row.id):
                _storage_unavailable(request)
        elif row.mode != "create":
            raise standarts.ConflictError(
                detail="Replacement is no longer pending.", code="UPLOAD_NOT_PENDING", instance=str(request.url),
            )
        ttl = config.transfer_jwt_ttl_seconds()
        expires = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=ttl)
        fresh = _archive_job(
            uuid.uuid4().hex, build.mod_id, build.id, row.pack_format, row.mode, ttl, expires
        )
        if row.mode == "create":
            build.job_id = fresh.id
            build.file_ref = f"mods/{build.mod_id}/builds/{fresh.id}"
        row.id, row.expires_at, row.status = fresh.id, expires, fresh.status
        row.transfer_url, row.ws_url = fresh.transfer_url, fresh.ws_url
        await session.commit()
    UPLOAD_JOBS.pop(upload_id, None)
    return _store_job(fresh)


@router.get(
    "/uploads/{upload_id}",
    tags=["Upload"],
    summary="Get upload status",
    description="Includes live Storage progress while an archive is pending.",
    status_code=200,
    response_model=UploadStatusRead,
    response_model_exclude_none=True,
    response_description="Upload job status.",
    responses=UPLOAD_ACCESS_ERRORS,
)
async def get_upload(request: Request, upload_id: str) -> UploadStatusRead:
    # Upload completion can be handled by another worker; a process-local
    # cached snapshot must not make the user poll a stale status indefinitely.
    job = await _load_job(upload_id, fresh=True)
    if job is None:
        _raise_not_found(request, "UPLOAD_NOT_FOUND", "Upload not found.")
    await _require_upload_access(request, job)
    _trace_upload(job.id)
    progress = await _progress(job.id) if job.kind == "mod_archive" and job.status == "created" else None
    return UploadStatusRead(status=job.status, progress=progress, expires_at=job.expires_at)


@router.post(
    "/uploads/{upload_id}/credential",
    tags=["Upload"],
    summary="Renew upload credentials",
    response_model=UploadRead,
    response_model_exclude_none=True,
    responses=UPLOAD_COMMAND_ERRORS,
)
async def renew_upload_credential(request: Request, upload_id: str) -> UploadRead:
    """Refresh a queued upload without changing its signed target or queue ID."""
    job = await _load_job(upload_id, fresh=True)
    if job is None or job.kind not in VALID_UPLOAD_KINDS:
        _raise_not_found(request, "UPLOAD_NOT_FOUND", "Upload not found.")
    await _require_upload_access(request, job)
    _trace_upload(job.id)
    if job.status != "created":
        raise standarts.ConflictError(
            detail="Upload is no longer awaiting a file.",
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
        if job.kind == "mod_archive":
            if (
                not job.build_id or old.get("build_id") != job.build_id or old.get("mod_id") != job.owner_id
                or old.get("target_path") != f"mods/{job.owner_id}/builds/{job.id}"
            ):
                raise ValueError("missing build target")
            old = {key: old[key] for key in (
                "job_id", "transfer_kind", "mod_id", "build_id", "target_path", "pack_format"
            )}
        if old.get("job_id") != job.id:
            raise ValueError("credential job mismatch")
        claims = {key: value for key, value in old.items() if key not in {"aud", "iss", "iat", "exp", "nbf"}}
        refreshed = tools.create_transfer_jwt(claims, audience="storage", ttl_seconds=ttl)
        if not refreshed:
            raise ValueError("cannot sign transfer credential")
    except (jwt.PyJWTError, ValueError, TypeError, KeyError) as exc:
        logger.warning("Cannot renew upload credential job_id=%s: %s", upload_id, type(exc).__name__)
        raise standarts.InternalServerError(detail="Upload credential unavailable.", instance=str(request.url), code="STORAGE_UNAVAILABLE") from exc
    transfer_url, ws_url = _make_transfer_urls(job.id, refreshed)
    expires_at = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=ttl)
    async with catalog.AsyncSessionLocal() as session:
        row = await session.get(catalog.UploadJob, upload_id, with_for_update=True)
        if row is None:
            _raise_not_found(request, "UPLOAD_NOT_FOUND", "Upload not found.")
        if row.status != "created" or row.transfer_url != job.transfer_url:
            raise standarts.ConflictError(
                detail="Upload changed while renewing.", code="UPLOAD_NOT_PENDING", instance=str(request.url),
            )
        row.expires_at = expires_at
        row.transfer_url = transfer_url
        row.ws_url = ws_url
        await session.commit()
    return _store_job(
        job.model_copy(
            update={
                "transfer_url": transfer_url,
                "ws_url": ws_url,
                "expires_at": expires_at,
            }
        )
    )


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

    token_data = tools.decode_transfer_jwt(token, audience="manager", issuer="storage")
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
    if job.status in {"completed", "failed"}:
        # A retry may follow a lost response after either durable outcome.
        _cache_committed_job_status(job_id, job.status)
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
