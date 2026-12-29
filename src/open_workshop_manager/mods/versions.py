"""Version lifecycle and build-scoped relationships."""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime
from typing import Any, NoReturn

from fastapi import APIRouter, Query, Request, Response
from sqlalchemy import delete, func, insert, select, text

from open_workshop_manager import mod_events, standarts, tools
from open_workshop_manager.api_models import BuildDetail, BuildRead
from open_workshop_manager.games.mod_counts import adjust_game_mod_count
from open_workshop_manager.limits import LIMITS
from open_workshop_manager.mods.author_counts import adjust_author_counts, is_listed
from open_workshop_manager.mods.build_models import (
    BuildEdit,
    BuildEditRead,
    Id,
    Publish,
    Rename,
    VersionCreate,
    VersionDetail,
    VersionRead,
    VersionsPage,
)
from open_workshop_manager.sql_logic import sql_catalog as db
from open_workshop_manager.sql_logic.sql_catalog import BuildRelation as R
from open_workshop_manager.sql_logic.sql_catalog import (
    DependencyGroup,
    Mod,
)
from open_workshop_manager.sql_logic.sql_catalog import ModBuild as B
from open_workshop_manager.sql_logic.sql_catalog import ModVersion as V
from open_workshop_manager.sql_logic.sql_catalog import (
    build_tags,
    relation_tags,
)

BUILD_ERRORS: dict[int | str, dict[str, Any]] = {
    401: standarts.UNAUTHORIZED_RESPONSE_SPEC,
    403: standarts.FORBIDDEN_RESPONSE_SPEC,
    404: standarts.response_spec(
        standarts.build_problem(404, code="BUILD_NOT_FOUND"),
        "Version or build not found.",
    ),
    409: standarts.response_spec(
        standarts.build_problem(409, code="INVALID_BUILD"),
        "The requested change conflicts with the current release or its rules.",
    ),
    422: standarts.response_spec(
        standarts.build_problem(422, code=standarts.VALIDATION_ERROR_CODE),
        "Invalid fields or combination of build constraints.",
    ),
}

router = APIRouter(prefix="/mods/{mod_id}", tags=["Versions"], responses=BUILD_ERRORS)


def invalid(detail: str, code: str = "INVALID_BUILD") -> NoReturn:
    raise standarts.ConflictError(detail=detail, code=code)


def missing() -> NoReturn:
    raise standarts.NotFoundError(
        detail="Version or build not found.", code="BUILD_NOT_FOUND"
    )


async def require_edit(request, mod_id, *rights):
    access = await tools.access_mod_action(request=request, mod_id=mod_id)
    for right in rights:
        tools.require_access_right(request, access, getattr(access.edit, right))
    return access


async def lock_mod(session, mod_id):
    mod = await session.get(Mod, mod_id, with_for_update=True)
    if mod is None:
        missing()
    if not mod.game:
        invalid("Assign the mod to a game first.")
    return mod


async def check_game_change(session, mod_id, target_game_id):
    """The mod is locked. Clean versions and builds follow the FK cascade."""
    if not target_game_id:
        invalid("A versioned mod needs a game.", "MOD_GAME_REQUIRED")
    if await session.scalar(
        select(R.id).where((R.mod_id == mod_id) | (R.target_mod_id == mod_id)).limit(1)
    ):
        invalid("Remove build relations before changing games.", "MOD_GAME_HAS_LINKS")
    if await session.scalar(
        select(B.id)
        .join(build_tags, build_tags.c.build_id == B.id)
        .where(B.mod_id == mod_id)
        .limit(1)
    ):
        invalid("Remove build tags before changing games.", "TAG_GAME_MISMATCH")
    if await session.scalar(
        select(B.id).where(B.mod_id == mod_id, B.status == "staging").limit(1)
    ):
        invalid("Wait for pending uploads before changing games.", "UPLOAD_PENDING")


async def owned(session, model, key, mod_id):
    obj = await session.get(model, key, with_for_update=True)
    if obj is None or obj.mod_id != mod_id:
        missing()
    return obj


def active():
    return (B.status == "published", V.status == "published")


def latest_builds():
    """Correlate by mod, never by file creation time or numeric version ID."""
    last = V.__table__.alias("latest")
    return (
        select(B.id, B.mod_id, V.version_order)
        .join(V, V.id == B.version_id)
        .where(
            *active(),
            V.version_order
            == select(func.max(last.c.version_order))
            .where(last.c.mod_id == B.mod_id, last.c.status == "published")
            .correlate(B)
            .scalar_subquery(),
        )
        .subquery()
    )


def version_view(v):
    return dict(
        id=v.id,
        mod_id=v.mod_id,
        name=v.name,
        status=v.status,
        version_order=v.version_order,
        published_at=v.published_at,
    )


def build_view(b):
    return {
        key: getattr(b, key)
        for key in (
            "id",
            "mod_id",
            "version_id",
            "filename",
            "status",
            "supersedes_id",
            "pack_format",
            "content_hash",
            "size_direct",
            "size_unpacked",
            "size_torrent",
            "published_at",
        )
    }


async def tags_by(session, table, column, ids):
    result = defaultdict(list)
    if ids:
        for key, tag in await session.execute(
            select(column, table.c.tag_id)
            .where(column.in_(ids))
            .order_by(table.c.tag_id)
        ):
            result[key].append(tag)
    return result


async def visible_targets(request, ids):
    allowed = set()
    ids = sorted(set(ids))
    for start in range(0, len(ids), 512):
        allowed.update(
            await tools.access_mods(
                request=request, mods_ids=ids[start : start + 512], check_mode=True
            )
        )
    return allowed


async def read_rules(session, request, build_ids, *, editor=False):
    by_build = defaultdict(list)
    if not build_ids:
        return by_build
    rows = (
        await session.execute(
            select(R, Mod.public)
            .join(Mod, Mod.id == R.target_mod_id)
            .where(R.build_id.in_(build_ids))
            .order_by(R.id)
        )
    ).all()
    visible = await visible_targets(request, [r.target_mod_id for r, _ in rows])
    tags = await tags_by(
        session, relation_tags, relation_tags.c.relation_id, [r.id for r, _ in rows]
    )
    visible_groups = Counter(
        r.any_of_group_id
        for r, _ in rows
        if r.target_mod_id in visible and r.any_of_group_id
    )
    for r, public in rows:
        if r.target_mod_id not in visible:
            if editor:
                by_build[r.build_id].append({"warning": "INACCESSIBLE_TARGET"})
            continue
        item = {
            c.name: getattr(r, c.name)
            for c in R.__table__.columns
            if c.name not in ("game_id", "mod_id")
        }
        if not editor and r.any_of_group_id and visible_groups[r.any_of_group_id] < 2:
            item["any_of_group_id"] = None
        item["target_build_tag_ids"] = tags[r.id]
        if editor and public == 2:
            item["warning"] = "PRIVATE_TARGET"
        by_build[r.build_id].append(item)
    return by_build


async def _check_read(request: Request, mod_id: int, editor: bool) -> None:
    if editor:
        await require_edit(request, mod_id, "new_version")
    else:
        await tools.access_mods(request=request, mods_ids=[mod_id])


async def _build_details(session, request: Request, builds, *, editor: bool):
    ids = [b.id for b in builds]
    tags = await tags_by(session, build_tags, build_tags.c.build_id, ids)
    rules = await read_rules(session, request, ids, editor=editor)
    return [
        dict(**build_view(b), tag_ids=tags[b.id], relations=rules[b.id]) for b in builds
    ]


@router.get("/builds/{build_id}", response_model=BuildDetail, summary="Get mod build")
async def get_build(request: Request, mod_id: Id, build_id: Id, editor: bool = False):
    """Read the exact file pinned by a modpack, including its current rules."""
    await _check_read(request, mod_id, editor)
    async with db.AsyncSessionLocal() as session:
        query = (
            select(B)
            .join(V, V.id == B.version_id)
            .where(B.id == build_id, B.mod_id == mod_id)
        )
        if not editor:
            query = query.where(*active())
        build = await session.scalar(query)
        if build is None:
            missing()
        return (await _build_details(session, request, [build], editor=editor))[0]


@router.get(
    "/versions/{version_id}", response_model=VersionDetail, summary="Get mod version"
)
async def get_version(
    request: Request, mod_id: Id, version_id: Id, editor: bool = False
):
    """Read one release and its files by permanent version ID."""
    await _check_read(request, mod_id, editor)
    async with db.AsyncSessionLocal() as session:
        version = await session.get(V, version_id)
        if (
            version is None
            or version.mod_id != mod_id
            or (not editor and version.status != "published")
        ):
            missing()
        query = select(B).where(B.version_id == version_id)
        if not editor:
            query = query.where(B.status == "published")
        builds = (await session.scalars(query.order_by(B.id.desc()))).all()
        return dict(
            **version_view(version),
            builds=await _build_details(session, request, builds, editor=editor),
        )


@router.post(
    "/versions",
    status_code=201,
    response_model=VersionRead,
    summary="Create mod version",
)
async def create_version(
    request: Request, response: Response, mod_id: Id, payload: VersionCreate
):
    """Create an unpublished version. Replaying a request key returns the original version."""
    await require_edit(request, mod_id, "new_version")
    async with db.AsyncSessionLocal() as session:
        mod = await lock_mod(session, mod_id)
        row = await session.scalar(
            select(V).where(V.mod_id == mod_id, V.request_id == payload.request_id)
        )
        if row:
            if row.name != payload.name:
                invalid("Request key already in use.")
        else:
            row = V(
                mod_id=mod_id,
                game_id=mod.game,
                name=payload.name,
                request_id=payload.request_id,
            )
            session.add(row)
            await session.commit()
        response.headers["Location"] = f"/mods/{mod_id}/versions/{row.id}?editor=true"
        return version_view(row)


@router.patch("/versions/{version_id}", response_model=VersionRead)
async def rename_version(request: Request, mod_id: Id, version_id: Id, payload: Rename):
    """Rename a release without changing order, file keys or references."""
    await require_edit(request, mod_id, "new_version")
    async with db.AsyncSessionLocal() as session:
        await lock_mod(session, mod_id)
        row = await owned(session, V, version_id, mod_id)
        row.name = payload.name
        await session.commit()
        return version_view(row)


@router.get("/versions", response_model=VersionsPage)
async def list_versions(
    request: Request,
    mod_id: Id,
    tag_ids: list[Id] = Query(default_factory=list, max_length=LIMITS.build.tags_max),
    before_id: Id | None = Query(None),
    limit: int = Query(20, ge=LIMITS.page.min, le=LIMITS.page.max),
    editor: bool = False,
):
    """Read versions by descending release order. Editor mode includes unpublished files."""
    await _check_read(request, mod_id, editor)
    async with db.AsyncSessionLocal() as session:
        files = select(B).where(B.mod_id == mod_id)
        query = select(V).where(V.mod_id == mod_id)
        if not editor:
            files = files.where(B.status == "published")
            query = query.where(V.status == "published")
        if tag_ids:
            matches = (
                select(build_tags.c.build_id)
                .where(build_tags.c.tag_id.in_(tag_ids))
                .group_by(build_tags.c.build_id)
                .having(func.count() == len(set(tag_ids)))
            )
            files = files.where(B.id.in_(matches))
        if tag_ids or not editor:
            query = query.where(files.where(B.version_id == V.id).exists())
        if before_id:
            cursor = await session.get(V, before_id)
            if (
                not cursor
                or cursor.mod_id != mod_id
                or (not editor and cursor.version_order is None)
            ):
                missing()
            if cursor.version_order is None:
                query = query.where(V.version_order.is_not(None) | (V.id < before_id))
            else:
                query = query.where(V.version_order < cursor.version_order)
        query = query.order_by(
            V.version_order.is_(None).desc(), V.version_order.desc(), V.id.desc()
        )
        page = (await session.execute(query.limit(limit + 1))).scalars().all()
        items = {v.id: dict(**version_view(v), builds=[]) for v in page[:limit]}
        builds = (
            (
                await session.execute(
                    files.where(B.version_id.in_(items.keys())).order_by(B.id.desc())
                )
            )
            .scalars()
            .all()
        )
        for build in await _build_details(session, request, builds, editor=editor):
            items[build["version_id"]]["builds"].append(build)
        return {
            "items": list(items.values()),
            "pagination": {
                "page_size": limit,
                "has_next": len(page) > limit,
                "next": page[limit - 1].id if len(page) > limit else None,
            },
        }


async def validate_rules(session, b, rules):
    bounds = {v for r in rules for v in (r.lower_version_id, r.upper_version_id) if v}
    versions = {
        v.id: v
        for v in (await session.execute(select(V).where(V.id.in_(bounds)))).scalars()
    }
    ids = {r.target_build_id for r in rules if r.target_build_id}
    files = {
        f.id: f
        for f in (await session.execute(select(B).where(B.id.in_(ids)))).scalars()
    }
    groups = Counter(r.any_of_group_id for r in rules if r.any_of_group_id)
    seen = set()
    for r in rules:
        if r.target_mod_id == b.mod_id:
            invalid("Self reference.")
        if r.target_build_id:
            target = files.get(r.target_build_id)
            if (
                not target
                or target.mod_id != r.target_mod_id
                or target.status != "published"
            ):
                invalid("Invalid target build.")
        for key in (r.lower_version_id, r.upper_version_id):
            if key and (
                key not in versions
                or versions[key].mod_id != r.target_mod_id
                or versions[key].version_order is None
            ):
                invalid("Invalid version boundary.")
        if (
            r.lower_version_id
            and r.upper_version_id
            and versions[r.lower_version_id].version_order
            > versions[r.upper_version_id].version_order
        ):
            invalid("Reversed range.")
        if groups[r.any_of_group_id] == 1:
            r.any_of_group_id = None
        key = (
            r.kind,
            r.any_of_group_id,
            r.target_mod_id,
            r.target_build_id,
            r.lower_version_id,
            r.upper_version_id,
            r.lower_inclusive,
            r.upper_inclusive,
            tuple(r.target_build_tag_ids),
        )
        if key in seen:
            invalid("Duplicate rule.")
        seen.add(key)


async def replace_rules(session, b, rules):
    await validate_rules(session, b, rules)
    await session.execute(delete(R).where(R.build_id == b.id))
    await session.execute(
        delete(DependencyGroup).where(DependencyGroup.build_id == b.id)
    )
    groups = {}
    for key in sorted({r.any_of_group_id for r in rules if r.any_of_group_id}):
        groups[key] = DependencyGroup(build_id=b.id)
        session.add(groups[key])
    await session.flush()
    rows = []
    for r in rules:
        row = R(
            build_id=b.id,
            mod_id=b.mod_id,
            game_id=b.game_id,
            any_of_group_id=groups[r.any_of_group_id].id if r.any_of_group_id else None,
            **r.model_dump(exclude={"any_of_group_id", "target_build_tag_ids"}),
        )
        session.add(row)
        rows.append(row)
    await session.flush()
    tags = [
        dict(relation_id=row.id, tag_id=t, game_id=b.game_id)
        for row, rule in zip(rows, rules)
        for t in rule.target_build_tag_ids
    ]
    if tags:
        await session.execute(insert(relation_tags), tags)


@router.patch(
    "/builds/{build_id}", response_model=BuildEditRead, summary="Update mod build"
)
async def edit_build(request: Request, mod_id: Id, build_id: Id, payload: BuildEdit):
    """Replace the supplied tag list and/or complete rules atomically. Group keys are local to this payload."""
    rights = []
    if payload.tag_ids is not None:
        rights.append("tags")
    if payload.relations is not None:
        rights.append("dependencies")
    access = await require_edit(request, mod_id, *rights)
    targets = {r.target_mod_id for r in payload.relations or []}
    if targets:
        await tools.access_mods(request=request, mods_ids=sorted(targets))
    async with db.AsyncSessionLocal() as session:
        mods = (
            (
                await session.execute(
                    select(Mod)
                    .where(Mod.id.in_(targets | {mod_id}))
                    .order_by(Mod.id)
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        b = await owned(session, B, build_id, mod_id)
        if b.status == "draft":
            tools.require_access_right(request, access, access.edit.new_version)
        if b.status not in ("draft", "published"):
            invalid("Build is not editable.")
        if len(mods) != len(targets | {mod_id}) or any(
            m.game != b.game_id or (m.id != mod_id and m.condition != 0) for m in mods
        ):
            invalid("Invalid target game or unpublished mod.")
        tag_ids = set(payload.tag_ids or []) | {
            t for r in payload.relations or [] for t in r.target_build_tag_ids
        }
        if tag_ids:
            found = await session.execute(
                select(db.Tag.id)
                .where(db.Tag.id.in_(tag_ids), db.Tag.game_id == b.game_id)
                .with_for_update()
            )
            if set(found.scalars()) != tag_ids:
                invalid("Unknown or cross-game tag.")
        if payload.tag_ids is not None:
            await session.execute(
                delete(build_tags).where(build_tags.c.build_id == b.id)
            )
            if payload.tag_ids:
                await session.execute(
                    insert(build_tags),
                    [
                        dict(build_id=b.id, tag_id=t, game_id=b.game_id)
                        for t in set(payload.tag_ids)
                    ],
                )
        if payload.relations is not None:
            current = (
                set(
                    (
                        await session.scalars(
                            select(R.target_mod_id).where(R.build_id == b.id)
                        )
                    )
                )
                - targets
            )
            if current and await visible_targets(request, current) != current:
                invalid(
                    "Cannot replace rules containing hidden targets.",
                    "INACCESSIBLE_TARGET",
                )
            await replace_rules(session, b, payload.relations)
        await session.flush()
        updated = (await _build_details(session, request, [b], editor=True))[0]
        await session.commit()
        return {
            **updated,
            "warnings": [
                {"code": "PRIVATE_TARGET", "mod_id": m.id}
                for m in mods
                if m.id != mod_id and m.public == 2
            ],
        }


async def refresh_card(session, mod):
    """Update the cached sizes and publication counters under the mod lock."""
    await session.flush()
    current = await session.scalar(
        select(B)
        .join(V, V.id == B.version_id)
        .where(B.mod_id == mod.id, *active())
        .order_by(V.version_order.desc(), B.published_at.desc(), B.id.desc())
        .limit(1)
    )
    if current is None:
        invalid(
            "The last available build cannot be withdrawn. Publish a replacement or delete the mod."
        )
    first = mod.condition != 0
    if first:
        if mod.source != "local" and mod.source_id is not None:
            other = await session.scalar(
                select(Mod.id)
                .where(
                    Mod.id != mod.id,
                    Mod.source == mod.source,
                    Mod.source_id == mod.source_id,
                    Mod.condition == 0,
                )
                .limit(1)
                .with_for_update()
            )
            if other:
                invalid("Source already published.", "MOD_SOURCE_ALREADY_EXISTS")
        mod.condition = 0
        if is_listed(mod.condition, mod.public):
            await adjust_author_counts(session, mod.id, 1)
        await adjust_game_mod_count(session, mod.game, 1)
    mod.size_direct = current.size_direct
    mod.size_torrent = current.size_torrent
    mod.size_unpacked = current.size_unpacked
    mod.date_update_file = current.published_at
    await mod_events.enqueue_mod_event(
        session,
        mod_events.MOD_EVENT_ADDED if first else mod_events.MOD_EVENT_CHANGED,
        mod.id,
        mod.name,
        mod.description,
        mod.public,
    )


@router.post("/builds/{build_id}/publish", response_model=BuildRead)
async def publish(request: Request, mod_id: Id, build_id: Id, payload: Publish):
    """Publish a staged file. Only the first file can set the release position."""
    await require_edit(request, mod_id, "new_version")
    async with db.AsyncSessionLocal() as session:
        mod = await lock_mod(session, mod_id)
        b = await owned(session, B, build_id, mod_id)
        v = await owned(session, V, b.version_id, mod_id)
        if b.status == "published":
            return build_view(b)
        if b.status != "draft" or v.status == "withdrawn" or not b.size_direct:
            invalid("File is not ready to publish.")
        now = datetime.now()
        if v.status == "draft":
            if payload.before_version_id:
                anchor = await owned(session, V, payload.before_version_id, mod_id)
                if anchor.version_order is None:
                    invalid("Cannot insert before a draft.")
                position = anchor.version_order
                # Descending updates avoid transient duplicate keys in MySQL.
                await session.execute(
                    text(
                        "UPDATE mod_versions SET version_order=version_order+1 "
                        "WHERE mod_id=:mod AND version_order>=:pos ORDER BY version_order DESC"
                    ),
                    {"mod": mod_id, "pos": position},
                )
            else:
                position = (
                    await session.scalar(
                        select(func.max(V.version_order)).where(V.mod_id == mod_id)
                    )
                    or 0
                ) + 1
            v.version_order = position
            v.status = "published"
            v.published_at = now
        elif payload.before_version_id:
            invalid("An existing release keeps its position.")
        b.status = "published"
        b.published_at = now
        await refresh_card(session, mod)
        await session.commit()
        return build_view(b)


@router.post("/builds/{build_id}/withdraw", response_model=BuildRead)
async def withdraw(request: Request, mod_id: Id, build_id: Id):
    """Withdraw a file without redirecting existing pins or renumbering releases."""
    await require_edit(request, mod_id, "new_version")
    async with db.AsyncSessionLocal() as session:
        mod = await lock_mod(session, mod_id)
        b = await owned(session, B, build_id, mod_id)
        if b.status == "withdrawn":
            return build_view(b)
        if b.status != "published":
            invalid("Only published files can be withdrawn.")
        b.status = "withdrawn"
        await session.flush()
        if not await session.scalar(
            select(B.id)
            .where(B.version_id == b.version_id, B.status == "published")
            .limit(1)
        ):
            version = await owned(session, V, b.version_id, mod_id)
            version.status = "withdrawn"
        await refresh_card(session, mod)
        await session.commit()
        return build_view(b)
