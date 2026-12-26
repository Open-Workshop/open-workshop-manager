"""Profile REST routes."""

from __future__ import annotations

import datetime
from typing import Literal
from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import RedirectResponse
from sqlalchemy import func, insert, select, update
from sqlalchemy.exc import IntegrityError

from open_workshop_manager import permissions, reputation, settings as config, standarts, tools
from open_workshop_manager.api_helpers import (
    ensure_fields_not_none,
    ensure_non_empty_patch,
    make_list_response,
)
from open_workshop_manager.api_models import (
    ProfileGeneralRead,
    ProfilePatch,
    ProfilePasswordPatch,
    ProfilePermissionPatch,
    ProfilePrivateRead,
    ProfileSearchListResponse,
    ProfileSearchRead,
    ProfileRead,
    ProfileRatingRead,
    ProfileRatingState,
    ProfileRightsPatch,
    ProfileRightsRead,
    RatingHistoryRead,
    RatingHistoryListResponse,
    RatingVoteUpsert,
)
from open_workshop_manager.limits import LIMITS
from open_workshop_manager.sql_logic import sql_account as account
from open_workshop_manager.sql_logic import sql_catalog as catalog
from open_workshop_manager.social.usernames import is_username_conflict

router = APIRouter()

PROFILE_INCLUDE_FIELDS = {"general", "rating", "rights", "private"}
ProfileIncludeField = Literal["general", "rating", "rights", "private"]


def _raise_profile_not_found(request: Request) -> None:
    raise standarts.StandardAPIError(
        status_code=404,
        title="Not Found",
        detail="Profile not found.",
        code="PROFILE_NOT_FOUND",
        instance=str(request.url),
    )


async def _lock_active_profile(session, request: Request, user_id: int) -> account.Account:
    row = await session.get(account.Account, user_id, with_for_update=True)
    if row is None:
        _raise_profile_not_found(request)
    if not row.username:
        raise standarts.ConflictError(
            detail="Profile is being deleted or no longer exists.",
            code="PROFILE_UNAVAILABLE", instance=str(request.url),
        )
    return row


PROFILE_NOT_FOUND_RESPONSE = standarts.response_spec(
    standarts.build_problem(
        404,
        title="Not Found",
        detail="Profile not found.",
        code="PROFILE_NOT_FOUND",
    ),
    "Profile not found.",
)


async def _profile_general_payload(
    session,
    row: account.Account,
    now: datetime.datetime,
) -> ProfileGeneralRead:
    summary = await reputation.load_profile_content_summary(session, profile_id=int(row.id))
    return ProfileGeneralRead(
        id=int(row.id),
        username=str(getattr(row, "username", "") or ""),
        about=str(getattr(row, "about", "") or ""),
        avatar_url=str(getattr(row, "avatar_url", "") or ""),
        grade=str(getattr(row, "grade", "") or ""),
        comments=int(getattr(row, "comments", 0) or 0),
        author_mods=int(getattr(row, "author_mods", 0) or 0),
        registration_date=getattr(row, "registration_date", now),
        rating=summary.rating,
        votes_count=summary.votes_count,
        mute=bool(getattr(row, "mute_until", None) and getattr(row, "mute_until") > now),
        mute_until=getattr(row, "mute_until", None),
    )


def _profile_search_payload(row: account.Account) -> ProfileSearchRead:
    return ProfileSearchRead(
        id=int(row.id),
        username=str(getattr(row, "username", "")),
        grade=str(getattr(row, "grade", "") or ""),
    )


def _profile_private_payload(row: account.Account) -> ProfilePrivateRead:
    return ProfilePrivateRead(
        last_username_reset=getattr(row, "last_username_reset", None),
        last_password_reset=getattr(row, "last_password_reset", None),
        yandex=bool(getattr(row, "yandex_id", None)),
        google=bool(getattr(row, "google_id", None)),
    )


async def _profile_rights_payload(session, row: account.Account) -> ProfileRightsRead:
    role = await permissions.get_rights_set(session, row)
    rules = permissions.parse_rules(role.permissions)
    rules.update(permissions.parse_rules(row.permissions_override))
    return ProfileRightsRead(
        admin=bool(getattr(row, "admin", False)),
        rights_set_id=row.rights_set_id,
        effective_rights_set_id=role.id,
        permissions_override=row.permissions_override or "",
        permissions=permissions.serialize_rules(rules),
    )


def _normalize_include(request: Request, include: list[str]) -> set[str]:
    normalized = {item.strip() for item in include if item and item.strip()}
    unknown = normalized.difference(PROFILE_INCLUDE_FIELDS)
    if unknown:
        raise standarts.StandardAPIError(
            status_code=400,
            title="Bad Request",
            detail="Unsupported include field.",
            code="UNSUPPORTED_INCLUDE_FIELD",
            instance=str(request.url),
            context={"field": sorted(unknown)[0], "allowed": sorted(PROFILE_INCLUDE_FIELDS)},
        )
    if not normalized:
        normalized = {"general"}
    return normalized


def _raise_profile_right_denied(request: Request, right) -> None:
    reason_code = str(getattr(right, "reason_code", "") or "forbidden")
    detail = str(getattr(right, "reason", "") or "Forbidden")
    if reason_code in {"muted", "cooldown"}:
        raise standarts.TooEarlyError(
            detail=detail,
            instance=str(request.url),
            context={"reason_code": reason_code},
        )
    raise standarts.ForbiddenError(
        detail=detail,
        instance=str(request.url),
        context={"reason_code": reason_code},
    )


@router.get(
    "/profiles",
    tags=["Profile"],
    summary="Search profiles",
    description=(
        "Returns a paginated list of profiles filtered by nickname substring.\n\n"
        "Use this endpoint to look up users by nickname when adding authors."
    ),
    status_code=200,
    response_model=ProfileSearchListResponse,
    response_model_exclude_none=True,
    response_description="Paginated profile search results.",
)
async def list_profiles(
    request: Request,
    page_size: int = Query(
        default=10,
        ge=1,
        le=100,
        description="Maximum number of profiles to return per page.",
    ),
    page: int = Query(0, ge=0, description="Zero-based page index."),
    username: str = Query(
        ...,
        min_length=1,
        max_length=LIMITS.profile.username_max,
        description="Case-insensitive substring filter for the profile nickname.",
    ),
):
    username_query = username.strip()
    if not username_query:
        return make_list_response([], page=page, page_size=page_size, total=0)

    async with account.AsyncSessionLocal() as session:
        base_stmt = (
            select(account.Account)
            .where(account.Account.username.is_not(None))
            .where(account.Account.username != "")
        )
        count_stmt = select(func.count()).select_from(account.Account).where(
            account.Account.username.is_not(None),
            account.Account.username != "",
            account.Account.username.ilike(f"%{username_query}%"),
        )
        list_stmt = (
            base_stmt.where(account.Account.username.ilike(f"%{username_query}%"))
            .order_by(account.Account.username.asc(), account.Account.id.asc())
        )

        total = int((await session.scalar(count_stmt)) or 0)
        offset = page * page_size
        rows = (await session.execute(list_stmt.offset(offset).limit(page_size))).scalars().all()

    items = [_profile_search_payload(row).model_dump(mode="json", exclude_none=True) for row in rows]
    return make_list_response(items, page=page, page_size=page_size, total=total)


@router.get(
    "/profiles/{user_id}",
    tags=["Profile"],
    summary="Get profile",
    description=(
        "Returns a profile by user ID.\n\n"
        "Use `include` to opt in to the `general`, `rating`, `private`, and `rights` sections. The rating section contains direct profile votes."
    ),
    status_code=200,
    response_model=ProfileRead,
    response_model_exclude_none=True,
    response_description="Profile object.",
)
async def get_profile(
    request: Request,
    user_id: int,
    include: list[ProfileIncludeField] = Query(
        default_factory=lambda: ["general"],
        description="Profile sections to include in the response.",
    ),
) -> ProfileRead:
    include_set = _normalize_include(request, include)
    if "private" in include_set or "rights" in include_set:
        async with account.AsyncSessionLocal() as session:
            if await session.get(account.Account, user_id) is None:
                _raise_profile_not_found(request)
        access_result = await tools.access_profile(request=request, profile_id=user_id)
        if not access_result.authenticated:
            raise standarts.UnauthorizedError(instance=str(request.url))
        if user_id != access_result.owner_id and not access_result.info.meta.value:
            raise standarts.ForbiddenError(
                detail=access_result.info.meta.reason,
                instance=str(request.url),
                context={"reason_code": access_result.info.meta.reason_code},
            )

    voter_id = None
    if "rating" in include_set:
        access_state = await account.check_access(request=request)
        if access_state and access_state.authenticated:
            voter_id = access_state.owner_id

    async with account.AsyncSessionLocal() as session:
        row = await session.get(account.Account, user_id)
        if row is None:
            _raise_profile_not_found(request)
        if not row.username and ("private" in include_set or "rights" in include_set):
            _raise_profile_not_found(request)

        result = ProfileRead()
        now = datetime.datetime.now()

        if "general" in include_set:
            result.general = await _profile_general_payload(session, row, now)

        if "rating" in include_set:
            current_vote = (
                await reputation.current_vote_value(
                    session, voter_id=voter_id, target_type="profile", target_id=user_id
                )
                if voter_id is not None
                else None
            )
            result.rating = ProfileRatingState(
                profile_id=user_id,
                rating=int(row.rating or 0),
                votes_count=int(row.votes_count or 0),
                current_vote=current_vote,
            )

        if "private" in include_set or "rights" in include_set:
            if "private" in include_set:
                result.private = _profile_private_payload(row)
            if "rights" in include_set:
                result.rights = await _profile_rights_payload(session, row)

        return result


@router.put(
    "/profiles/{user_id}/rating",
    tags=["Profile"],
    summary="Rate profile",
    description=(
        "Sets the current user's vote for a profile.\n\n"
        "Send `value=1` to upvote, `value=-1` to downvote, or `value=0` to clear "
        "the current vote. Profile votes update the stored approval percentage and "
        "active vote count, while the response returns the updated approval "
        "percentage and active vote count. The profile summary shown by "
        "`GET /profiles/{user_id}` is derived from the user's authored mods and "
        "modpacks."
    ),
    status_code=200,
    response_model=ProfileRatingRead,
    response_model_exclude_none=True,
    response_description="Updated profile approval percentage.",
    responses={401: standarts.UNAUTHORIZED_RESPONSE_SPEC, 403: standarts.FORBIDDEN_RESPONSE_SPEC, 404: PROFILE_NOT_FOUND_RESPONSE},
)
async def put_profile_rating(
    request: Request,
    user_id: int,
    payload: RatingVoteUpsert,
) -> ProfileRatingRead:
    access_result = await tools.access_profile(request=request, profile_id=user_id)
    if not access_result.authenticated:
        raise standarts.UnauthorizedError(instance=str(request.url))
    if not access_result.vote_for_reputation.value:
        _raise_profile_right_denied(request, access_result.vote_for_reputation)

    async with account.AsyncSessionLocal() as session:
        row = await _lock_active_profile(session, request, user_id)

        summary = await reputation.apply_profile_vote(
            session,
            voter_id=int(access_result.owner_id),
            profile=row,
            value=int(payload.value),
        )
        await session.commit()
        return ProfileRatingRead(
            profile_id=user_id,
            rating=summary.rating,
            votes_count=summary.votes_count,
        )


@router.get(
    "/profiles/{user_id}/rating/history",
    tags=["Profile"],
    summary="Get vote history",
    description=(
        "Returns the latest stored vote state for each mod or profile this user has rated."
    ),
    status_code=200,
    response_model=RatingHistoryListResponse,
    response_model_exclude_none=True,
    response_description="Paginated latest vote states.",
    responses={404: PROFILE_NOT_FOUND_RESPONSE},
)
async def get_profile_rating_history(
    request: Request,
    user_id: int,
    page_size: int = Query(
        default=LIMITS.page.default,
        ge=LIMITS.page.min,
        le=LIMITS.page.max,
        description="Maximum number of history items to return per page.",
    ),
    page: int = Query(0, ge=0, description="Zero-based page index."),
):
    access_result = await tools.access_profile(request=request, profile_id=user_id)
    if not access_result.authenticated:
        raise standarts.UnauthorizedError(instance=str(request.url))
    if user_id != access_result.owner_id and not access_result.info.meta.value:
        raise standarts.ForbiddenError(
            detail=access_result.info.meta.reason,
            instance=str(request.url),
            context={"reason_code": access_result.info.meta.reason_code},
        )

    async with account.AsyncSessionLocal() as session:
        row = await session.get(account.Account, user_id)
        if row is None:
            _raise_profile_not_found(request)

        offset = page * page_size
        total, rows = await reputation.load_vote_history_page(
            session,
            voter_id=user_id,
            offset=offset,
            limit=page_size,
        )

    items = [
        RatingHistoryRead.model_validate(row).model_dump(mode="json", exclude_none=True)
        for row in rows
    ]
    return make_list_response(items, page=page, page_size=page_size, total=total)


@router.get(
    "/profiles/{user_id}/avatar",
    tags=["Profile"],
    summary="Get profile avatar",
    description="Redirects to the current profile avatar URL.",
    status_code=307,
)
async def get_avatar(request: Request, user_id: int):
    async with account.AsyncSessionLocal() as session:
        avatar_url = await session.scalar(
            select(account.Account.avatar_url).where(account.Account.id == user_id)
        )

    if avatar_url is None:
        _raise_profile_not_found(request)

    if not avatar_url:
        return Response(status_code=204)

    avatar_url_str = str(avatar_url)
    if avatar_url_str.startswith("local"):
        ext = avatar_url_str.split(".")[-1]
        return RedirectResponse(url=f"{config.STORAGE_URL}/download/avatar/{user_id}.{ext}")

    return RedirectResponse(url=avatar_url_str)


@router.delete(
    "/profiles/{user_id}/avatar",
    tags=["Profile"],
    summary="Delete profile avatar",
    description="Deletes the current profile avatar.",
    status_code=204,
)
async def delete_avatar(request: Request, user_id: int) -> Response:
    access_result = await tools.access_profile(request=request, profile_id=user_id)
    if not access_result.authenticated:
        raise standarts.UnauthorizedError(instance=str(request.url))
    if not access_result.edit.avatar.value:
        raise standarts.ForbiddenError(
            detail=access_result.edit.avatar.reason,
            instance=str(request.url),
            context={"reason_code": access_result.edit.avatar.reason_code},
        )

    async with account.AsyncSessionLocal() as session:
        row = await _lock_active_profile(session, request, user_id)

        avatar_url = str(getattr(row, "avatar_url", "") or "")
        if avatar_url.startswith("local"):
            ext = avatar_url.split(".")[-1]
            if not await tools.storage_file_delete(type="avatar", path=f"{row.id}.{ext}"):
                raise standarts.AvatarDeletionFailedError(instance=str(request.url))
        row.avatar_url = ""
        await session.commit()

    return Response(status_code=204)


@router.patch(
    "/profiles/{user_id}",
    tags=["Profile"],
    summary="Update profile",
    description="Updates the editable general profile fields.",
    status_code=200,
    response_model=ProfileGeneralRead,
    response_model_exclude_none=True,
    response_description="Updated general profile data.",
)
async def patch_profile(
    request: Request,
    user_id: int,
    payload: ProfilePatch,
) -> ProfileGeneralRead:
    access_result = await tools.access_profile(request=request, profile_id=user_id)
    if not access_result.authenticated:
        raise standarts.UnauthorizedError(instance=str(request.url))

    data = payload.model_dump(exclude_unset=True)
    ensure_non_empty_patch(data)
    ensure_fields_not_none(
        request,
        data,
        ("username", "about", "grade"),
        detail="Profile patch fields cannot be null.",
    )

    now = datetime.datetime.now()

    async with account.AsyncSessionLocal() as session:
        row = await _lock_active_profile(session, request, user_id)

        if "username" in data and not access_result.edit.nickname.value:
            _raise_profile_right_denied(request, access_result.edit.nickname)
        if "about" in data and not access_result.edit.description.value:
            _raise_profile_right_denied(request, access_result.edit.description)
        if "grade" in data and not access_result.edit.grade.value:
            _raise_profile_right_denied(request, access_result.edit.grade)
        if "mute_until" in data and not access_result.edit.mute.value:
            _raise_profile_right_denied(request, access_result.edit.mute)

        if "username" in data:
            username = str(data["username"])
            if len(username) < LIMITS.profile.username_min:
                raise standarts.PreconditionRequiredError(
                    detail="Username is too short.",
                    instance=str(request.url),
                )
            if len(username) > LIMITS.profile.username_max:
                raise standarts.PayloadTooLargeError(
                    detail="Username is too long.",
                    instance=str(request.url),
                )
            existing = (
                await session.execute(
                    select(account.Account.id).where(
                        account.Account.username == username,
                        account.Account.id != user_id,
                    )
                )
            ).first()
            if existing:
                raise standarts.ConflictError(
                    detail="Username already exists.",
                    instance=str(request.url),
                    code="PROFILE_USERNAME_ALREADY_EXISTS",
                )
            row.username = username
            row.last_username_reset = now

        if "about" in data:
            about = str(data["about"])
            if len(about) > LIMITS.profile.about_max:
                raise standarts.PayloadTooLargeError(
                    detail="About is too long.",
                    instance=str(request.url),
                )
            row.about = about

        if "grade" in data:
            grade = str(data["grade"])
            if len(grade) < LIMITS.profile.grade_min:
                raise standarts.PreconditionRequiredError(
                    detail="Grade is too short.",
                    instance=str(request.url),
                )
            if len(grade) > LIMITS.profile.grade_max:
                raise standarts.PayloadTooLargeError(
                    detail="Grade is too long.",
                    instance=str(request.url),
                )
            row.grade = grade

        if "mute_until" in data:
            mute_until = data["mute_until"]
            if mute_until is not None and not isinstance(mute_until, datetime.datetime):
                raise standarts.BadRequestError(
                    detail="Invalid mute_until value.",
                    instance=str(request.url),
                )
            if mute_until is not None and mute_until <= now:
                raise standarts.PreconditionRequiredError(
                    detail="Mute end date must be in the future.",
                    instance=str(request.url),
                )
            row.mute_until = mute_until

        try:
            await session.commit()
        except IntegrityError as error:
            await session.rollback()
            if not is_username_conflict(error):
                raise
            raise standarts.ConflictError(
                detail="Username already exists.",
                instance=str(request.url),
                code="PROFILE_USERNAME_ALREADY_EXISTS",
            ) from error
        return await _profile_general_payload(session, row, now)


@router.patch(
    "/profiles/{user_id}/rights",
    tags=["Profile"],
    summary="Update profile rights",
    description="Updates the profile moderation and permission flags.",
    status_code=200,
    response_model=ProfileRightsRead,
    response_model_exclude_none=True,
    response_description="Updated profile rights.",
)
async def patch_profile_rights(
    request: Request,
    user_id: int,
    payload: ProfileRightsPatch,
) -> ProfileRightsRead:
    access_result = await tools.access_profile(request=request, profile_id=user_id)
    if not access_result.authenticated:
        raise standarts.UnauthorizedError(instance=str(request.url))
    if not access_result.edit.rights.value:
        raise standarts.ForbiddenError(
            detail=access_result.edit.rights.reason,
            instance=str(request.url),
            context={"reason_code": access_result.edit.rights.reason_code},
        )

    data = payload.model_dump(exclude_unset=True)
    ensure_non_empty_patch(data)
    ensure_fields_not_none(request, data, ("admin",), detail="Admin cannot be null.")

    async with account.AsyncSessionLocal() as session:
        row = await _lock_active_profile(session, request, user_id)

        if "rights_set_id" in data and data["rights_set_id"] is not None:
            if await session.get(account.RightsSet, data["rights_set_id"]) is None:
                raise standarts.NotFoundError(detail="Rights set not found.", instance=str(request.url))
        if "permissions_override" in data:
            try:
                data["permissions_override"] = await permissions.validate_rules(session, data["permissions_override"])
            except ValueError as exc:
                raise standarts.BadRequestError(detail=str(exc), instance=str(request.url)) from exc
        for key, value in data.items():
            setattr(row, key, value)
        result = await _profile_rights_payload(session, row)
        await session.commit()
        return result


@router.put(
    "/profiles/{user_id}/rights/permissions/{code}",
    tags=["Profile"],
    summary="Set an individual permission override",
    description="Set a permission to true or false, or use null to inherit it from the account's rights set.",
    response_model=ProfileRightsRead,
)
async def put_profile_permission(request: Request, user_id: int, code: str, payload: ProfilePermissionPatch) -> ProfileRightsRead:
    access_result = await tools.access_profile(request=request, profile_id=user_id)
    if not access_result.authenticated:
        raise standarts.UnauthorizedError(instance=str(request.url))
    if not access_result.edit.rights.value:
        raise standarts.ForbiddenError(detail=access_result.edit.rights.reason, instance=str(request.url))
    async with account.AsyncSessionLocal() as session:
        row = await _lock_active_profile(session, request, user_id)
        try:
            await permissions.validate_rules(session, f"{code}=0")
        except ValueError as exc:
            raise standarts.BadRequestError(detail=str(exc), instance=str(request.url)) from exc
        rules = permissions.parse_rules(row.permissions_override)
        if payload.value is None:
            rules.pop(code, None)
        else:
            rules[code] = payload.value
        row.permissions_override = permissions.serialize_rules(rules)
        result = await _profile_rights_payload(session, row)
        await session.commit()
        return result


@router.patch(
    "/profiles/{user_id}/password",
    tags=["Profile"],
    summary="Update profile password",
    description="Changes the profile password.",
    status_code=204,
)
async def patch_profile_password(
    request: Request,
    user_id: int,
    payload: ProfilePasswordPatch,
) -> Response:
    access_result = await tools.access_profile(request=request, profile_id=user_id)
    if not access_result.authenticated:
        raise standarts.UnauthorizedError(instance=str(request.url))
    if not access_result.edit.password.value:
        _raise_profile_right_denied(request, access_result.edit.password)

    if len(payload.new_password) < LIMITS.profile.password_min:
        raise standarts.PreconditionRequiredError(
            detail="Password is too short.",
            instance=str(request.url),
        )
    if len(payload.new_password) > LIMITS.profile.password_max:
        raise standarts.PayloadTooLargeError(
            detail="Password is too long.",
            instance=str(request.url),
        )

    import bcrypt

    async with account.AsyncSessionLocal() as session:
        row = await _lock_active_profile(session, request, user_id)
        added_password = not bool(row.password_hash)
        row.password_hash = bcrypt.hashpw(payload.new_password.encode("utf-8"), bcrypt.gensalt(9)).decode("utf-8")
        row.last_password_reset = datetime.datetime.now()
        if not added_password:
            await session.execute(
                update(account.Session)
                .where(account.Session.owner_id == user_id, account.Session.broken.is_(None))
                .values(broken="password changed")
            )
        await session.commit()

    response = Response(status_code=204)
    if added_password and access_result.owner_id == user_id:
        from open_workshop_manager.social.api_session import _set_auth_analytics_cookie
        _set_auth_analytics_cookie(response, "linked", "password", user_id)
    return response


@router.delete(
    "/profiles/{user_id}/password",
    tags=["Profile"],
    summary="Delete profile password",
    description="Removes the profile password hash.",
    status_code=204,
)
async def delete_profile_password(request: Request, user_id: int) -> Response:
    access_result = await tools.access_profile(request=request, profile_id=user_id)
    if not access_result.authenticated:
        raise standarts.UnauthorizedError(instance=str(request.url))
    if not access_result.edit.password.value:
        _raise_profile_right_denied(request, access_result.edit.password)

    async with account.AsyncSessionLocal() as session:
        row = await _lock_active_profile(session, request, user_id)
        had_password = bool(row.password_hash)
        row.password_hash = None
        row.last_password_reset = datetime.datetime.now()
        if had_password:
            await session.execute(
                update(account.Session)
                .where(account.Session.owner_id == user_id, account.Session.broken.is_(None))
                .values(broken="password removed")
            )
        await session.commit()

    return Response(status_code=204)


@router.delete(
    "/profiles/{user_id}",
    tags=["Profile"],
    summary="Delete profile",
    description="Hides the profile and starts durable avatar cleanup; final deletion follows its completion.",
    status_code=202,
)
async def delete_profile(request: Request, user_id: int) -> Response:
    access_result = await tools.access_profile(request=request, profile_id=user_id)
    if not access_result.authenticated:
        raise standarts.UnauthorizedError(instance=str(request.url))
    if not access_result.delete.value:
        raise standarts.ForbiddenError(
            detail=access_result.delete.reason,
            instance=str(request.url),
            context={"reason_code": access_result.delete.reason_code},
        )

    async with account.AsyncSessionLocal() as session:
        row = await session.get(account.Account, user_id, with_for_update=True)
        if row is None:
            _raise_profile_not_found(request)

        existing = await session.get(account.ProfileDeletion, user_id)
        if existing is not None:
            return Response(status_code=202)
        if row.username is None:
            return Response(status_code=204)
        avatar_url = str(getattr(row, "avatar_url", "") or "")
        avatar_path = None
        if avatar_url.startswith("local"):
            avatar_path = f"{row.id}.{avatar_url.split('.')[-1]}"
        pending_upload = await session.scalar(
            select(catalog.UploadJob.id).where(
                catalog.UploadJob.kind == "profile_avatar",
                catalog.UploadJob.owner_type == "profile",
                catalog.UploadJob.owner_id == user_id,
                catalog.UploadJob.status == "created",
            ).limit(1)
        )
        session.add(account.ProfileDeletion(
            account_id=user_id, avatar_path=avatar_path,
            cleanup_webp=pending_upload is not None, retry_at=None,
        ))
        await session.execute(
            update(account.Session)
            .where(account.Session.owner_id == user_id)
            .values(broken="account deleted")
        )

        row.username = None
        for key in ("about", "avatar_url", "grade"):
            setattr(row, key, "")
        await session.commit()

    return Response(status_code=202)
