import asyncio
import datetime
import hashlib
import json
import logging
import secrets
import uuid
from typing import Literal, Mapping, NoReturn, Sequence, overload

import aiohttp
import bcrypt
import jwt
from fastapi import HTTPException, Request
from sqlalchemy import delete, desc, func, select
from sqlalchemy.orm import InstrumentedAttribute

from open_workshop_manager import access_client, outbound_http
from open_workshop_manager import settings as config
from open_workshop_manager import standarts
from open_workshop_manager.sql_logic import sql_account as account
from open_workshop_manager.sql_logic import sql_catalog as catalog

logger = logging.getLogger(__name__)

TRANSFER_JWT_ALG = "HS256"
_TOKEN_CHECK_CACHE: set[tuple[str, str, bytes]] = set()


async def check_token(token_name: str, token: str) -> bool:
    """
    Check if the provided token matches the stored token hash for the given token name.

    Args:
        token_name (str): The name of the token to check.
        token (str): The token to compare with the stored token hash.

    Returns:
        bool: True if the provided token matches the stored token hash, False otherwise.
    """
    # Получаем значение хеша токена из config по имени token_name
    stored_token_hash = getattr(config, token_name, None)

    if stored_token_hash is None:
        logger.warning("Токен `%s` не найден в config!", token_name)
        return False

    stored_token = str(stored_token_hash)
    if not stored_token:
        return False

    if stored_token.startswith("$2"):
        cache_key = (
            token_name,
            stored_token,
            hashlib.sha256(token.encode()).digest(),
        )
        if cache_key in _TOKEN_CHECK_CACHE:
            return True

        try:
            is_valid = await asyncio.to_thread(
                bcrypt.checkpw,
                token.encode(),
                stored_token.encode(),
            )
        except ValueError:
            return False
        if is_valid:
            _TOKEN_CHECK_CACHE.add(cache_key)
        return is_valid

    return secrets.compare_digest(token, stored_token)


def create_transfer_jwt(
    payload: dict,
    audience: str,
    ttl_seconds: int,
    issuer: str = "manager",
) -> str | None:
    secret = getattr(config, "TRANSFER_JWT_SECRET", None)
    if not secret:
        return None
    now = datetime.datetime.now(datetime.timezone.utc)
    claims = dict(payload)
    claims.update(
        {
            "aud": audience,
            "iss": issuer,
            "iat": int(now.timestamp()),
            "exp": int((now + datetime.timedelta(seconds=ttl_seconds)).timestamp()),
        }
    )
    return jwt.encode(claims, secret, algorithm=TRANSFER_JWT_ALG)


def decode_transfer_jwt(token: str, *, audience: str, issuer: str) -> dict | None:
    secret = getattr(config, "TRANSFER_JWT_SECRET", None)
    if not secret:
        return None
    try:
        return jwt.decode(
            token,
            secret,
            algorithms=[TRANSFER_JWT_ALG],
            audience=audience,
            issuer=issuer,
            options={"require": ["exp", "iat", "aud", "iss"]},
        )
    except jwt.PyJWTError:
        return None


def _normalize_mod_ids(mods_ids: list[int] | int) -> list[int]:
    if isinstance(mods_ids, int):
        return [mods_ids]
    return [int(mod_id) for mod_id in mods_ids]


def _raise_access_service_error(
    instance: str,
    exc: Exception,
) -> NoReturn:
    problem = getattr(exc, "problem", None)
    if problem is not None:
        raise HTTPException(
            status_code=problem.status,
            detail=problem.model_dump(mode="json", exclude_none=True),
        ) from exc

    status_code = getattr(exc, "status_code", None)
    if status_code in {408, 504}:
        raise standarts.GatewayTimeoutError(
            detail="Access service timeout",
            instance=instance,
        ) from exc
    if status_code is not None:
        detail = (
            getattr(exc, "response_text", None) or "Access service rejected request"
        )
        raise HTTPException(status_code=status_code, detail=detail) from exc
    raise standarts.InternalServerError(
        detail="Access service unavailable",
        instance=instance,
    ) from exc


def _mod_status_allowed(
    status: access_client.ModResponse | access_client.ModpackResponse,
    *,
    edit: bool,
    catalog: bool,
) -> bool:
    if edit:
        return bool(status.edit.title.value)
    if catalog:
        return bool(status.catalog.value)
    download_right = getattr(status, "download", None)
    if download_right is not None:
        return bool(download_right.value)
    info_right = getattr(status, "info", None)
    if info_right is not None:
        return bool(info_right.value)
    return False


def _allowed_mod_ids(
    access_result: Mapping[
        int, access_client.ModResponse | access_client.ModpackResponse
    ],
    normalized_mod_ids: list[int],
    *,
    edit: bool,
    catalog: bool,
) -> list[int]:
    allowed_ids: list[int] = []
    for mod_id in normalized_mod_ids:
        status = access_result.get(mod_id)
        if status is None:
            continue
        if _mod_status_allowed(status, edit=edit, catalog=catalog):
            allowed_ids.append(mod_id)
    return allowed_ids


def require_access_authenticated(request: Request, access_result: object) -> None:
    try:
        owner_id = int(getattr(access_result, "owner_id", -1))
    except (TypeError, ValueError):
        owner_id = -1

    if not getattr(access_result, "authenticated", False) or owner_id < 0:
        raise standarts.UnauthorizedError(instance=str(request.url))


def _raise_forbidden_from_right(request: Request, right: object | None) -> None:
    raise standarts.ForbiddenError(
        detail=getattr(right, "reason", "Forbidden"),
        instance=str(request.url),
        context={"reason_code": getattr(right, "reason_code", "forbidden")},
    )


def require_access_right(
    request: Request,
    access_result: object,
    right: object | None,
) -> None:
    require_access_authenticated(request, access_result)
    if not getattr(right, "value", False):
        _raise_forbidden_from_right(request, right)


def require_any_access_right(
    request: Request,
    access_result: object,
    rights: Sequence[object | None],
) -> None:
    require_access_authenticated(request, access_result)
    if any(getattr(right, "value", False) for right in rights):
        return
    fallback_right = next((right for right in rights if right is not None), None)
    _raise_forbidden_from_right(request, fallback_right)


async def access_admin(request: Request) -> bool:
    """
    Asynchronously checks a legacy admin-only gate through the access service.

    Args:
        request (Request): The request object.

    Returns:
        bool: True when the access service grants the legacy admin-only right.

    Raises:
        standarts.UnauthorizedError: If the session is invalid.
        standarts.ForbiddenError: If the access service denies the legacy admin-only right.
    """
    try:
        access_result = await access_client.resolve_admin(request=request)
    except access_client.AccessServiceError as exc:
        _raise_access_service_error(str(request.url), exc)
    require_access_right(request, access_result, access_result.allowed)
    return True


def str_to_list(string: str | list) -> list:
    """
    Convert a string representation of a list to an actual list.

    Parameters:
        string (str): The string representation of the list.

    Returns:
        list: The converted list. If the conversion fails, an empty list is returned.
    """
    if isinstance(string, list):
        return string
    try:
        parsed = json.loads(string)
    except (TypeError, json.JSONDecodeError):
        return []

    return parsed if isinstance(parsed, list) else []


async def resources_serialize(
    resources: Sequence[catalog.Resource], only_urls: bool = False
) -> list[dict] | list[str]:
    """
    Serializes a list of `catalog.Resource` objects into a list of dictionaries or a list of strings.

    Args:
        resources (list[catalog.Resource]): A list of `catalog.Resource` objects to be serialized.
        only_urls (bool, optional): If set to `True`, only the `real_url` attribute of each resource will be included in the serialized list. Defaults to `False`.

    Returns:
        list[dict] | list[str]: A list of dictionaries containing the serialized resource information, or a list of strings if `only_urls` is `True`.
    """
    if only_urls:
        real_urls: list[str] = []
        for resource in resources:
            real_urls.append(resource.real_url)
        return real_urls

    real_resources: list[dict[str, object]] = []
    for resource in resources:
        real_resources.append(
            {
                "id": resource.id,
                "type": resource.type,
                "sort_order": resource.sort_order,
                "url": resource.real_url,
                "size": resource.size,
                "owner_id": resource.owner_id,
                "owner_type": resource.owner_type,
                "created_at": resource.date_event,
                "updated_at": resource.date_event,
            }
        )
    return real_resources


@overload
async def anonymous_access_mods(
    user_id: int,
    mods_ids: list[int] | int,
    edit: bool = False,
    author_id: int | None = None,
    catalog: bool = False,
    *,
    check_mode: Literal[True],
) -> list[int]: ...


@overload
async def anonymous_access_mods(
    user_id: int,
    mods_ids: list[int] | int,
    edit: bool = False,
    author_id: int | None = None,
    catalog: bool = False,
    *,
    check_mode: Literal[False] = False,
) -> bool: ...


async def anonymous_access_mods(
    user_id: int,
    mods_ids: list[int] | int,
    edit: bool = False,
    author_id: int | None = None,
    catalog: bool = False,
    *,
    check_mode: bool = False,
) -> bool | list[int]:
    """
    Asynchronously checks if the given user has access to modify the specified mods.

    Parameters:
        user_id (int): The ID of the user.
        mods_ids (list[int]): A list of mod IDs.
        edit (bool, optional): Whether the user is allowed to edit the mods. Defaults to False.
        author_id (int | None, optional): Optional author context forwarded to the access service.
        check_mode (bool, optional): Whether to return a list of mod IDs that the user has access to. Defaults to False.

    Returns:
        bool or list[int]: If check_mode is True, returns a list of mod IDs that the user has access to. Otherwise, returns True if the user has access, False otherwise.
    """
    normalized_mod_ids = _normalize_mod_ids(mods_ids)

    try:
        access_result = await access_client.resolve_mods(
            mods_ids=normalized_mod_ids,
            author_id=author_id,
        )
    except access_client.AccessServiceError as exc:
        _raise_access_service_error("anonymous_access_mods", exc)

    allowed_ids = _allowed_mod_ids(
        access_result,
        normalized_mod_ids,
        edit=edit,
        catalog=catalog,
    )

    if check_mode:
        return allowed_ids

    return len(allowed_ids) == len(normalized_mod_ids)


@overload
async def access_mods(
    request: Request,
    mods_ids: list[int] | int,
    edit: bool = False,
    author_id: int | None = None,
    catalog: bool = False,
    *,
    check_mode: Literal[True],
) -> list[int]: ...


@overload
async def access_mods(
    request: Request,
    mods_ids: list[int] | int,
    edit: bool = False,
    author_id: int | None = None,
    catalog: bool = False,
    *,
    check_mode: Literal[False] = False,
) -> bool: ...


async def access_mods(
    request: Request,
    mods_ids: list[int] | int,
    edit: bool = False,
    author_id: int | None = None,
    catalog: bool = False,
    *,
    check_mode: bool = False,
) -> bool | list[int]:
    """
    Asynchronously checks the access permissions for a set of mods.

    Args:
        request (Request): The request object.
        mods_ids (list[int]): The list of mod IDs to check access for.
        edit (bool, optional): Whether to check for edit access. Defaults to False (read access).
        author_id (int | None, optional): Optional author context forwarded to the access service.
        catalog (bool, optional): When True, filter by catalog visibility instead of read access.
        check_mode (bool, optional): Whether to check in check mode. Defaults to False.

    Returns:
        If check_mode is True:
            - Returns a list of mod IDs that the user has access to.
            - Denied or unauthenticated access is represented by an empty list.
        If check_mode is False:
            - If access is granted: Returns True.
            - If access is denied: Raises `standarts.ForbiddenError`.
            - If the session key is invalid: Raises `standarts.UnauthorizedError`.
    """
    normalized_mod_ids = _normalize_mod_ids(mods_ids)

    if edit:
        access_context = await account.check_access(request=request)
        if (
            isinstance(access_context, bool)
            or not access_context.authenticated
            or access_context.owner_id < 0
        ):
            raise standarts.UnauthorizedError(instance=str(request.url))

    try:
        access_result = await access_client.resolve_mods(
            request=request,
            mods_ids=normalized_mod_ids,
            author_id=author_id,
        )
    except access_client.AccessServiceError as exc:
        _raise_access_service_error(str(request.url), exc)

    allowed_ids = _allowed_mod_ids(
        access_result,
        normalized_mod_ids,
        edit=edit,
        catalog=catalog,
    )

    if check_mode:
        return allowed_ids

    if len(allowed_ids) == len(normalized_mod_ids):
        return True

    raise standarts.ForbiddenError(instance=str(request.url))


async def access_mod_add(
    request: Request,
) -> access_client.ModAddResponse:
    try:
        return await access_client.resolve_mod_add(
            request=request,
        )
    except access_client.AccessServiceError as exc:
        _raise_access_service_error(str(request.url), exc)


async def access_modpack_add(
    request: Request,
) -> access_client.ModpackAddResponse:
    try:
        return await access_client.resolve_modpack_add(
            request=request,
        )
    except access_client.AccessServiceError as exc:
        _raise_access_service_error(str(request.url), exc)


async def access_genres(
    request: Request,
) -> access_client.SimpleCrudResponse:
    try:
        return await access_client.resolve_genres(
            request=request,
        )
    except access_client.AccessServiceError as exc:
        _raise_access_service_error(str(request.url), exc)


async def access_game_add(
    request: Request,
) -> access_client.GameAddResponse:
    try:
        return await access_client.resolve_game_add(
            request=request,
        )
    except access_client.AccessServiceError as exc:
        _raise_access_service_error(str(request.url), exc)


async def access_game_action(
    request: Request,
    game_id: int,
) -> access_client.GameResponse:
    try:
        return await access_client.resolve_game(
            request=request,
            game_id=game_id,
        )
    except access_client.AccessServiceError as exc:
        _raise_access_service_error(str(request.url), exc)


async def require_game_edit(request: Request, game_id: int) -> None:
    access = await access_game_action(request=request, game_id=game_id)
    require_access_right(request, access, access.edit.title)


async def access_profile(
    request: Request,
    profile_id: int,
) -> access_client.ProfileResponse:
    try:
        return await access_client.resolve_profile(
            request=request,
            profile_id=profile_id,
        )
    except access_client.AccessServiceError as exc:
        _raise_access_service_error(str(request.url), exc)


async def access_vote_for_reputation(
    request: Request,
) -> access_client.ProfileResponse:
    access_result = await account.check_access(request=request)
    if (
        isinstance(access_result, bool)
        or not access_result.authenticated
        or access_result.owner_id < 0
    ):
        raise standarts.UnauthorizedError(instance=str(request.url))

    profile_access = await access_profile(
        request=request, profile_id=access_result.owner_id
    )
    if not profile_access.authenticated:
        raise standarts.UnauthorizedError(instance=str(request.url))

    return profile_access


async def access_mod_action(
    request: Request,
    mod_id: int,
    *,
    author_id: int | None = None,
    mode: bool | None = None,
) -> access_client.ModResponse:
    try:
        return await access_client.resolve_mod(
            request=request,
            mod_id=mod_id,
            author_id=author_id,
            mode=mode,
        )
    except access_client.AccessServiceError as exc:
        _raise_access_service_error(str(request.url), exc)


async def access_modpack_action(
    request: Request,
    modpack_id: int,
    *,
    author_id: int | None = None,
    mode: bool | None = None,
) -> access_client.ModpackResponse:
    try:
        return await access_client.resolve_modpack(
            request=request,
            modpack_id=modpack_id,
            author_id=author_id,
            mode=mode,
        )
    except access_client.AccessServiceError as exc:
        _raise_access_service_error(str(request.url), exc)


@overload
async def access_modpacks(
    request: Request,
    modpack_ids: list[int] | int,
    edit: bool = False,
    author_id: int | None = None,
    catalog: bool = False,
    *,
    check_mode: Literal[True],
) -> list[int]: ...


@overload
async def access_modpacks(
    request: Request,
    modpack_ids: list[int] | int,
    edit: bool = False,
    author_id: int | None = None,
    catalog: bool = False,
    *,
    check_mode: Literal[False] = False,
) -> bool: ...


async def access_modpacks(
    request: Request,
    modpack_ids: list[int] | int,
    edit: bool = False,
    author_id: int | None = None,
    catalog: bool = False,
    *,
    check_mode: bool = False,
) -> bool | list[int]:
    normalized_mod_ids = _normalize_mod_ids(modpack_ids)

    if edit:
        access_context = await account.check_access(request=request)
        if (
            isinstance(access_context, bool)
            or not access_context.authenticated
            or access_context.owner_id < 0
        ):
            raise standarts.UnauthorizedError(instance=str(request.url))

    try:
        access_result = await access_client.resolve_modpacks(
            request=request,
            modpacks_ids=normalized_mod_ids,
            author_id=author_id,
        )
    except access_client.AccessServiceError as exc:
        _raise_access_service_error(str(request.url), exc)

    allowed_ids = _allowed_mod_ids(
        access_result,
        normalized_mod_ids,
        edit=edit,
        catalog=catalog,
    )

    if check_mode:
        return allowed_ids

    if len(allowed_ids) == len(normalized_mod_ids):
        return True

    raise standarts.ForbiddenError(instance=str(request.url))


async def check_game_exists(game_id: int) -> bool:
    """
    Asynchronously checks if a game with the given ID exists in the catalog.

    Parameters:
        game_id (int): The ID of the game to check.

    Returns:
        bool: True if a game with the given ID exists, False otherwise.
    """
    async with catalog.AsyncSessionLocal() as session:
        result = await session.get(catalog.Game, game_id)
        return bool(result)


async def storage_file_delete(
    type: str, path: str, *, request_id: str | None = None
) -> bool:
    """
    Deletes a file from the storage.

    Args:
        type (str): The type of the file.
        path (str): Path to the file to be deleted.

    Returns:
        bool: True if the file was successfully deleted, False otherwise.
    """

    if type not in {"archive", "jar", "resource", "avatar"}:
        logger.error("Unknown storage type for deletion: %s", type)
        return False
    return await _storage_delete_dedup_file(type, path, request_id=request_id)


def _storage_command_headers(operation: str, fields: dict, timeout: int) -> dict[str, str] | None:
    token = create_transfer_jwt(
        {"operation": operation, **fields},
        audience="storage-management",
        ttl_seconds=timeout + 30,
    )
    return {"Authorization": f"Bearer {token}"} if token else None


async def storage_torrent_bytes(selection: bytes) -> int | None:
    """Sign the exact, ordered JSON list of keys selected by Manager."""
    seconds = config.storage_timeout_seconds()
    headers = _storage_command_headers(
        "sizes", {"sha256": hashlib.sha256(selection).hexdigest()}, seconds
    )
    if not headers:
        return None
    headers["Content-Type"] = "application/json"
    timeout = aiohttp.ClientTimeout(total=seconds)
    try:
        async with outbound_http.session_scope(name="storage", timeout=timeout) as session:
            async with session.post(
                f"{config.STORAGE_INTERNAL_URL}/transfer/sizes",
                data=selection, headers=headers, timeout=timeout, allow_redirects=False,
            ) as response:
                if response.status != 200:
                    logger.warning("Storage size calculation failed status=%s", response.status)
                    return None
                data = await response.json()
                size = data.get("torrent_bytes") if isinstance(data, dict) else None
                if type(size) is int and size >= 0:
                    return size
    except (aiohttp.ClientError, TimeoutError, ValueError):
        logger.warning("Storage size calculation unavailable")
    return None


async def _storage_delete_dedup_file(
    storage_type: str, path: str, *, request_id: str | None = None
) -> bool:
    """Use one stable request ID until Loader confirms the queued operation."""
    request_id = request_id or str(uuid.uuid4())
    timeout_seconds = config.storage_delete_timeout_seconds()
    timeout = aiohttp.ClientTimeout(total=timeout_seconds)
    fields = {"type": storage_type, "path": path, "request_id": request_id}
    headers = _storage_command_headers("delete", fields, timeout_seconds)
    if headers is None:
        logger.error("Storage command signing is not configured")
        return False

    try:
        async with asyncio.timeout(timeout_seconds):
            async with outbound_http.session_scope(name="storage", timeout=timeout) as session:
                while True:
                    async with session.post(
                        f"{config.STORAGE_INTERNAL_URL}/transfer/delete",
                        data=fields, headers=headers, timeout=timeout,
                    ) as response:
                        if response.status == 200:
                            payload = await response.json()
                            expected_operation = "delete" if storage_type == "archive" else "delete_file"
                            return isinstance(payload, dict) and payload.get("operation") == expected_operation and payload.get("object_key") == f"{storage_type}/{path}"
                        if response.status != 202:
                            logger.warning("Queued storage delete failed type=%s status=%s", storage_type, response.status)
                            return False
                        payload = await response.json()
                        if not isinstance(payload, dict) or payload.get("request_id") != request_id or payload.get("status") not in {"queued", "running"}:
                            logger.warning("Queued storage delete returned an invalid job")
                            return False
                        retry = response.headers.get("Retry-After", "")
                        if not retry.isascii() or not retry.isdigit() or int(retry) <= 0:
                            logger.warning("Queued storage delete returned an invalid retry interval")
                            return False
                    await asyncio.sleep(int(retry))
    except (TimeoutError, aiohttp.ClientError, ValueError, TypeError):
        logger.warning("Queued storage delete could not be confirmed type=%s", storage_type)
        return False


async def storage_job_move(
    job_id: str, type: str, path: str
) -> tuple[int, dict | str, bool]:
    real_url = f"{config.STORAGE_INTERNAL_URL}/transfer/move"
    timeout_seconds = config.storage_timeout_seconds()
    timeout = aiohttp.ClientTimeout(total=timeout_seconds)
    fields = {"job_id": job_id, "type": type, "path": path}
    headers = _storage_command_headers("move", fields, timeout_seconds)
    if headers is None:
        return 503, "Storage command signing is not configured", False

    async with outbound_http.session_scope(name="storage", timeout=timeout) as session:
        async with session.post(
            real_url,
            timeout=timeout,
            data=fields,
            headers=headers,
        ) as resp:
            body = await resp.text()
            try:
                payload = json.loads(body)
            except json.JSONDecodeError:
                payload = body
            return resp.status, payload, resp.status == 200


async def _storage_job_command(
    job_id: str, action: Literal["progress", "abandon", "cancel"]
) -> dict | None:
    seconds = config.storage_delete_timeout_seconds()
    if action == "progress":
        seconds = min(3, seconds)
    timeout = aiohttp.ClientTimeout(total=seconds)
    fields = {"job_id": job_id}
    headers = _storage_command_headers(action, fields, seconds)
    if headers is None:
        return None
    try:
        async with outbound_http.session_scope(name="storage", timeout=timeout) as session:
            async with session.post(
                f"{config.STORAGE_INTERNAL_URL}/transfer/{action}",
                timeout=timeout, data=fields, headers=headers,
            ) as response:
                if action == "cancel":
                    if response.status == 409:
                        return {"canceled": False}
                    return {"canceled": True} if response.status == 204 else None
                if action == "abandon":
                    return {} if response.status == 204 else None
                if response.status == 200:
                    data = await response.json()
                    if isinstance(data, dict):
                        return data
    except (aiohttp.ClientError, TimeoutError, ValueError):
        logger.warning("Storage command %s failed job_id=%s", action, job_id)
    return None


async def storage_upload_progress(job_id: str) -> dict | None:
    """Read the incoming queue without renewing a ticket or touching stored files."""
    return await _storage_job_command(job_id, "progress")


async def storage_cancel_upload(job_id: str) -> bool | None:
    """False if the file is in use, None if cancellation cannot be confirmed."""
    result = await _storage_job_command(job_id, "cancel")
    return None if result is None else result["canceled"]


async def storage_retire_abandoned_job(job_id: str) -> bool:
    """Retire an inactive job in Loader; all uncertain outcomes are retried."""
    return await _storage_job_command(job_id, "abandon") is not None


async def delete_resources(
    owner_type: str, resources_ids: list[int] | None = None, owner_id: int = -1
) -> bool:
    """
    Deletes resources based on the owner type and resource IDs or owner ID.
    If resources_ids is not empty, the resources with the specified IDs will be deleted. If owner_id is not -1, the resources of the specified owner will be deleted.
    If both resources_ids and owner_id are empty, return False (call error).

    Args:
        owner_type (str): The type of the owner.
        resources_ids (list[int], optional): A list of resource IDs to delete. Defaults to an empty list.
        owner_id (int, optional): The ID of the owner. Defaults to -1.

    Returns:
        bool: True if the resources are successfully deleted, False otherwise.
    """
    # Нужно обязательно передать либо resources_ids либо owner_id (сами фильтры не противоречат друг другу, но не рекомендую использовать одновременно).
    # Если resources_ids будут удаляться конкретные ресурсы, а если owner_id, то ресурсы овнера (если без переданного списка, то все).

    if resources_ids is None:
        resources_ids = []

    if len(resources_ids) <= 0 and owner_id <= 0:
        return False

    logger.debug(
        "Delete resources start owner_type=%s owner_id=%s ids_count=%s",
        owner_type,
        owner_id,
        len(resources_ids),
    )
    async with catalog.AsyncSessionLocal() as session:
        query = select(catalog.Resource).where(
            catalog.Resource.owner_type == owner_type
        )

        if owner_id > 0:
            query = query.where(catalog.Resource.owner_id == owner_id)
        if len(resources_ids) > 0:
            query = query.where(catalog.Resource.id.in_(resources_ids))

        resources = {
            resource.id: resource.url
            for resource in (await session.execute(query)).scalars().all()
        }

    logger.debug("Delete resources found=%s", len(resources))
    deleted = []
    for resource in resources.keys():
        url = resources[resource]
        if url.startswith("local/"):
            delete_result = await storage_file_delete(
                type="resource", path=url.replace("local/", "")
            )

            if delete_result:
                deleted.append(resource)
            else:
                logger.warning(
                    "Delete Resources: Error: resource not deleted (%s)", resource
                )
        else:
            deleted.append(resource)

    if len(deleted) > 0:
        async with catalog.AsyncSessionLocal() as session:
            await session.execute(
                delete(catalog.Resource).where(catalog.Resource.id.in_(deleted))
            )
            await session.commit()
    else:
        logger.info("Delete Resources: No resources deleted")

    failed_count = len(resources) - len(deleted)
    logger.info(
        "Delete Resources: done total=%s deleted=%s failed=%s",
        len(resources),
        len(deleted),
        failed_count,
    )
    return failed_count == 0


def _sort_clause(
    sort_by: str, mapping: Mapping[str, InstrumentedAttribute], default: str
):
    value = (sort_by or "").strip()
    reverse = value.startswith("-")
    field = value[1:] if reverse else value
    if not field:
        field = default
    if field not in mapping:
        raise KeyError(field)
    clause = mapping[field]
    return desc(clause) if reverse else clause


def sort_mods(sort_by: str, dependents_count_stmt=None):
    mapping = {
        "name": catalog.Mod.name,
        "size_direct": catalog.ModBuild.size_direct,
        "size_torrent": catalog.ModBuild.size_torrent,
        "size_unpacked": catalog.ModBuild.size_unpacked,
        "created_at": catalog.Mod.date_creation,
        "file_date": func.coalesce(catalog.ModBuild.file_replaced_at, catalog.ModBuild.published_at),
        "updated_at": catalog.Mod.date_edit,
        "source": catalog.Mod.source,
        "downloads": catalog.Mod.downloads,
        "rating": catalog.Mod.rating,
        "public": catalog.Mod.public,
        "adult": catalog.Mod.adult,
        "game_id": catalog.Mod.game,
        "dependents_count": (
            dependents_count_stmt
            if dependents_count_stmt is not None
            else catalog.Mod.downloads
        ),
    }
    return _sort_clause(sort_by, mapping, default="downloads")


def sort_modpacks(sort_by: str):
    mapping = {
        "name": catalog.Modpack.name,
        "created_at": catalog.Modpack.date_creation,
        "updated_at": catalog.Modpack.date_edit,
        "source": catalog.Modpack.source,
        "downloads": catalog.Modpack.downloads,
        "rating": catalog.Modpack.rating,
        "public": catalog.Modpack.public,
        "adult": catalog.Modpack.adult,
        "game_id": catalog.Modpack.game,
    }
    return _sort_clause(sort_by, mapping, default="downloads")


def sort_games(sort_by: str):
    mapping = {
        "name": catalog.Game.name,
        "type": catalog.Game.type,
        "created_at": catalog.Game.creation_date,
        "source": catalog.Game.source,
        "mods_downloads": catalog.Game.mods_downloads,
        "mods_count": catalog.Game.mods_count,
    }
    return _sort_clause(sort_by, mapping, default="name")


def sort_resources(sort_by: str):
    mapping = {
        "sort_order": catalog.Resource.sort_order,
    }
    return _sort_clause(sort_by, mapping, default="sort_order")
