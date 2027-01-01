"""Version lifecycle and build-scoped relationships."""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime
from typing import Annotated, Any, NoReturn

from pydantic import ValidationError
from fastapi import APIRouter, Query, Request, Response
from sqlalchemy import delete, func, insert, select, text

from open_workshop_manager import mod_events, standarts, tools
from open_workshop_manager.api_models import BuildDetail, BuildRead
from open_workshop_manager.games.mod_counts import adjust_game_mod_count
from open_workshop_manager.limits import LIMITS
from open_workshop_manager.mods import catalog_search
from open_workshop_manager.mods.author_counts import adjust_author_counts, is_listed
from open_workshop_manager.mods.build_lifecycle import (
    require_idle_file,
    require_unreferenced,
)
from open_workshop_manager.mods.build_models import (
    BuildEdit,
    BuildEdited,
    Rule,
    FileLookup,
    Id,
    Publish,
    Rename,
    ResolvedFile,
    VersionCreate,
    VersionDetail,
    VersionRead,
    VersionsPage,
)
from open_workshop_manager.mods.build_sizes import LISTED, PUBLISHED, BuildSizes, select_files
from open_workshop_manager.mods.file_deletion import retire_file
from open_workshop_manager.mods.filenames import archive_format, archive_suffix
from open_workshop_manager.mods.relations import CONFLICT_KINDS
from open_workshop_manager.sql_logic import sql_catalog as db
from open_workshop_manager.sql_logic.sql_catalog import BuildRelation as R
from open_workshop_manager.sql_logic.sql_catalog import (
    Mod,
)
from open_workshop_manager.sql_logic.sql_catalog import ModBuild as B
from open_workshop_manager.sql_logic.sql_catalog import ModVersion as V
from open_workshop_manager.sql_logic.sql_catalog import (
    build_tags,
    relation_tags,
)

RelationLimit = Annotated[
    int | None,
    Query(ge=1, le=50, description="Preview up to this many public targets per category with totals. Omit for complete rules."),
]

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
    return PUBLISHED


def card_build_id(mod_id):
    current = db.search_builds.c
    return (
        select(current.build_id)
        .where(current.mod_id == mod_id, current.priority == 1)
        .correlate(Mod)
        .scalar_subquery()
    )


def with_card_build(stmt):
    return stmt.outerjoin(B, (B.mod_id == Mod.id) & (B.id == card_build_id(Mod.id)))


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
            "file_replaced_at",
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


async def _catalog_preview(session, build_ids, limit):
    # Preview only links whose targets can appear in the public catalog.
    # Work with narrow columns, then load tags and version names for the preview only.
    counts = {bid: dict(required=0, optional=0, conflicts=0, requirements=0) for bid in build_ids}
    rows = await session.execute(
        select(R.id, R.build_id, R.kind, R.target_mod_id, R.any_of_group_id)
        .join(Mod, Mod.id == R.target_mod_id)
        .where(R.build_id.in_(build_ids), *LISTED)
        .order_by(R.id)
    )
    picked, targets, requirements = [], set(), set()
    groups = Counter()
    for rid, bid, kind, target, group in rows:
        if group:
            groups[bid, group] += 1
        if kind == "required":
            key = (bid, "group", group) if group else (bid, "mod", target)
            if key not in requirements:
                counts[bid]["requirements"] += 1
                requirements.add(key)
        category = "conflicts" if kind in CONFLICT_KINDS else kind
        key = (bid, category, target)
        if key in targets:
            continue
        targets.add(key)
        counts[bid][category] += 1
        if counts[bid][category] <= limit:
            picked.append(rid)
    return picked, counts, groups


async def read_rules(session, request, build_ids, *, editor=False, relation_limit=None):
    by_build = defaultdict(list)
    if not build_ids:
        return by_build, {}
    query = select(R, Mod.public).join(Mod, Mod.id == R.target_mod_id).where(R.build_id.in_(build_ids))
    counts = {}
    if relation_limit is not None:
        if editor:
            invalid("Editor responses must include all rules.")
        picked, counts, visible_groups = await _catalog_preview(session, build_ids, relation_limit)
        if not picked:
            return by_build, counts
        query = query.where(R.id.in_(picked), *LISTED)
    rows = (await session.execute(query.order_by(R.id))).all()
    if relation_limit is None:
        visible = await visible_targets(request, [r.target_mod_id for r, _ in rows])
        visible_groups = Counter(
            (r.build_id, r.any_of_group_id)
            for r, _ in rows
            if r.target_mod_id in visible and r.any_of_group_id
        )
    else:
        visible = {r.target_mod_id for r, _ in rows}
    tags = await tags_by(
        session, relation_tags, relation_tags.c.relation_id, [r.id for r, _ in rows]
    )
    # Resolve display names once for the page. IDs remain the canonical constraints.
    bounds = {
        key
        for r, _ in rows if r.target_mod_id in visible
        for key in (r.lower_version_id, r.upper_version_id) if key
    }
    exact = {r.target_build_id for r, _ in rows if r.target_mod_id in visible and r.target_build_id}
    version_names = dict((await session.execute(
        select(V.id, V.name).where(V.id.in_(bounds), V.version_order.is_not(None))
    )).all()) if bounds else {}
    filenames = dict((await session.execute(
        select(B.id, B.filename).where(B.id.in_(exact), B.status == "published")
    )).all()) if exact else {}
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
        if (
            not editor
            and r.any_of_group_id
            and visible_groups[r.build_id, r.any_of_group_id] < 2
        ):
            item["any_of_group_id"] = None
        item["target_build_tag_ids"] = tags[r.id]
        item["lower_version_name"] = version_names.get(r.lower_version_id)
        item["upper_version_name"] = version_names.get(r.upper_version_id)
        item["target_filename"] = filenames.get(r.target_build_id)
        if editor and public == 2:
            item["warning"] = "PRIVATE_TARGET"
        by_build[r.build_id].append(item)
    return by_build, counts


async def _check_read(request: Request, mod_id: int, editor: bool) -> None:
    if editor:
        await require_edit(request, mod_id, "new_version")
    else:
        await tools.access_mods(request=request, mods_ids=[mod_id])


async def _build_details(session, request: Request, builds, *, editor: bool, relation_limit=None):
    ids = [b.id for b in builds]
    tags = await tags_by(session, build_tags, build_tags.c.build_id, ids)
    rules, counts = await read_rules(session, request, ids, editor=editor, relation_limit=relation_limit)
    return [
        dict(
            **build_view(b), edit_revision=b.edit_revision, tag_ids=tags[b.id],
            relations=rules[b.id], relation_counts=counts.get(b.id),
        )
        for b in builds
    ]


@router.get("/sizes", response_model=BuildSizes, summary="Get mod sizes across versions")
async def get_mod_sizes(request: Request, response: Response, mod_id: Id):
    """Authors, moderators of this game and site admins only.

    Counts every completed build across releases, including withdrawn files and
    drafts. Direct and unpacked bytes count each file. Torrent bytes count each
    distinct compressed chunk or whole JAR once. An unknown total is null.
    """
    access = await tools.access_mod_action(request=request, mod_id=mod_id)
    tools.require_access_right(request, access, access.sizes)
    response.headers["Cache-Control"] = "private, no-store"
    async with db.AsyncSessionLocal() as session:
        if await session.scalar(select(Mod.id).where(Mod.id == mod_id)) is None:
            raise standarts.NotFoundError(code="MOD_NOT_FOUND", detail="Mod not found.")
        files = await select_files(session, mod_id=mod_id, include_unpublished=True)
    return await files.sizes()


@router.get("/builds/{build_id}", response_model=BuildDetail, summary="Get mod build")
async def get_build(
    request: Request, mod_id: Id, build_id: Id, editor: bool = False,
    relation_limit: RelationLimit = None,
):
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
        return (await _build_details(session, request, [build], editor=editor, relation_limit=relation_limit))[0]


@router.get(
    "/versions/{version_id}", response_model=VersionDetail, summary="Get mod version"
)
async def get_version(
    request: Request, mod_id: Id, version_id: Id, editor: bool = False,
    relation_limit: RelationLimit = None,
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
        builds = (
            await session.scalars(query.order_by(*catalog_search.newest_build_first()))
        ).all()
        return dict(
            **version_view(version),
            builds=await _build_details(session, request, builds, editor=editor, relation_limit=relation_limit),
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
    relation_limit: RelationLimit = None,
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
                    files.where(B.version_id.in_(items.keys())).order_by(
                        *catalog_search.newest_build_first()
                    )
                )
            )
            .scalars()
            .all()
        )
        for build in await _build_details(session, request, builds, editor=editor, relation_limit=relation_limit):
            items[build["version_id"]]["builds"].append(build)
        return {
            "items": list(items.values()),
            "pagination": {
                "page_size": limit,
                "has_next": len(page) > limit,
                "next": page[limit - 1].id if len(page) > limit else None,
            },
        }


def scope(r, tags):
    return (
        r.kind in CONFLICT_KINDS, r.any_of_group_id, r.target_mod_id, r.target_build_id,
        r.lower_version_id, r.upper_version_id, r.lower_inclusive, r.upper_inclusive, tuple(tags),
    )


async def validate_rules(session, b, rules, replaced):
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
        key = scope(r, r.target_build_tag_ids)
        if key in seen:
            invalid("Duplicate rule.")
        seen.add(key)
    if seen:
        peers = list(await session.scalars(select(R).where(
            R.build_id == b.id, R.target_mod_id.in_({r.target_mod_id for r in rules}),
            R.id.not_in(replaced),
        )))
        tags = await tags_by(session, relation_tags, relation_tags.c.relation_id, [r.id for r in peers])
        if any(scope(r, tags[r.id]) in seen for r in peers):
            invalid("Duplicate rule.")


async def change_rules(session, request, b, delta):
    """The build row serializes this delta with other editors."""
    ids = set(delta.remove) | {r.id for r in delta.update}
    rows = {
        row.id: row for row in await session.scalars(
            select(R).where(R.build_id == b.id, R.id.in_(ids)).with_for_update()
        )
    } if ids else {}
    previous = {row.target_mod_id for row in rows.values()}
    if rows.keys() != ids or (previous and await visible_targets(request, previous) != previous):
        invalid("Rule unavailable.", "INACCESSIBLE_TARGET")

    previous_tags = await tags_by(session, relation_tags, relation_tags.c.relation_id, list(ids))
    changed = []
    for patch in delta.update:
        old = rows[patch.id]
        values = {k: getattr(old, k) for k in Rule.model_fields if k != "target_build_tag_ids"}
        values.update(patch.model_dump(exclude_unset=True, exclude={"id","target_build_tag_ids"}))
        tags = set(previous_tags[patch.id])
        changes = patch.target_build_tag_ids
        if changes:
            if tags.intersection(changes.add) or not tags.issuperset(changes.remove):
                invalid("Tag selection has changed.", "STALE_EDIT")
            tags.difference_update(changes.remove)
            tags.update(changes.add)
        try:
            changed.append(Rule(**values, target_build_tag_ids=sorted(tags)))
        except ValidationError:
            invalid("Invalid rule after applying changes.")
    changed.extend(delta.add)
    # Validate only groups affected by a membership change. A singleton must be
    # converted explicitly, so a hidden peer cannot silently become mandatory.
    groups = {r.any_of_group_id for r in [*rows.values(), *changed] if r.any_of_group_id}
    if groups:
        counts = Counter(r.any_of_group_id for r in changed if r.any_of_group_id)
        counts.update(dict((await session.execute(
            select(R.any_of_group_id, func.count()).where(
                R.build_id == b.id, R.any_of_group_id.in_(groups), R.id.not_in(ids)
            ).group_by(R.any_of_group_id)
        )).all()))
        if 1 in counts.values():
            invalid("An alternative group needs at least two rules.")
    await validate_rules(session, b, changed, ids)
    if delta.remove:
        await session.execute(delete(R).where(R.build_id == b.id, R.id.in_(delta.remove)))
    saved = []
    for i, r in enumerate(changed):
        row = rows[delta.update[i].id] if i < len(delta.update) else R(
            build_id=b.id, mod_id=b.mod_id, game_id=b.game_id
        )
        for field in Rule.model_fields:
            if field != "target_build_tag_ids":
                setattr(row, field, getattr(r, field))
        session.add(row)
        saved.append(row)
    await session.flush()
    tags = []
    for row, rule in zip(saved, changed):
        old = set(previous_tags[row.id])
        current = set(rule.target_build_tag_ids)
        if old - current:
            await session.execute(delete(relation_tags).where(
                relation_tags.c.relation_id == row.id, relation_tags.c.tag_id.in_(old-current)
            ))
        tags.extend(dict(relation_id=row.id, tag_id=t, game_id=b.game_id) for t in current-old)
    if tags:
        await session.execute(insert(relation_tags), tags)
    return [r.id for r in saved[len(delta.update):]]


async def change_tags(session, b, delta):
    tags = set(await session.scalars(
        select(build_tags.c.tag_id).where(build_tags.c.build_id == b.id)
    ))
    if tags.intersection(delta.add) or not tags.issuperset(delta.remove):
        invalid("Tag selection has changed.", "STALE_EDIT")
    if len(tags) + len(delta.add) - len(delta.remove) > LIMITS.build.tags_max:
        invalid("Too many tags.")
    if delta.remove:
        await session.execute(delete(build_tags).where(
            build_tags.c.build_id == b.id, build_tags.c.tag_id.in_(delta.remove)
        ))
    if delta.add:
        await session.execute(insert(build_tags), [
            dict(build_id=b.id, tag_id=t, game_id=b.game_id) for t in delta.add
        ])


@router.patch(
    "/builds/{build_id}", response_model=BuildEdited, summary="Update mod build"
)
async def edit_build(request: Request, mod_id: Id, build_id: Id, payload: BuildEdit):
    """Edit a build atomically. Renaming requires version access and a completed upload.

    Editing any unpublished build also requires version access. Editing never publishes a file.
    Send edit_revision as revision (0 for a new build). A stale edit returns 409.
    The limit applies to add + update + remove, not the existing rule count.
    Each update supplies an ID and only changed fields. Nested tags use add/remove.
    Alternative group IDs are local to this build.
    """
    rights = []
    if payload.tag_ids is not None:
        rights.append("tags")
    if payload.filename is not None:
        rights.append("new_version")
    if payload.relations is not None:
        rights.append("dependencies")
    access = await require_edit(request, mod_id, *rights)
    changed = payload.relations.add + payload.relations.update if payload.relations else []
    targets = {r.target_mod_id for r in changed if r.target_mod_id is not None}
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
        if b.edit_revision != payload.revision:
            invalid("Reload the build before editing.", "STALE_EDIT")
        if b.status != "published":
            tools.require_access_right(request, access, access.edit.new_version)
        if payload.filename is not None:
            if b.status == "staging":
                invalid("Wait for the upload to finish.", "UPLOAD_IN_PROGRESS")
            if archive_suffix(payload.filename) != archive_suffix(b.filename) or (
                b.pack_format != "unknown"
                and archive_format(payload.filename) != b.pack_format
            ):
                invalid("Keep the original file extension.", "INVALID_EXTENSION")
            await require_idle_file(session, b)
            b.filename = payload.filename
        if len(mods) != len(targets | {mod_id}) or any(
            m.game != b.game_id or (m.id != mod_id and m.condition != 0) for m in mods
        ):
            invalid("Invalid target game or unpublished mod.")
        tag_ids = set(payload.tag_ids.add if payload.tag_ids else []) | {
            t for r in changed for t in (r.target_build_tag_ids if isinstance(r, Rule)
            else r.target_build_tag_ids.add if r.target_build_tag_ids else [])
        }
        if tag_ids:
            found = await session.execute(
                select(db.Tag.id)
                .where(db.Tag.id.in_(tag_ids), db.Tag.game_id == b.game_id)
                .with_for_update()
            )
            if set(found.scalars()) != tag_ids:
                invalid("Unknown or cross-game tag.")
        if payload.tag_ids:
            await change_tags(session, b, payload.tag_ids)
        added = await change_rules(session, request, b, payload.relations) if payload.relations else []
        b.edit_revision += 1
        updated = BuildEdited(revision=b.edit_revision, added_ids=added)
        await session.commit()
        return updated


async def refresh_card(session, mod, *, publish_stub: bool = False):
    """Update publication counters and notify consumers under the mod lock."""
    await catalog_search.refresh(session, mod.id)
    if not publish_stub and await session.scalar(select(card_build_id(mod.id))) is None:
        invalid(
            "Keep at least one published build or delete the mod.", "LAST_PUBLISHED_BUILD"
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
    await mod_events.enqueue_mod_event(
        session,
        mod_events.MOD_EVENT_ADDED if first else mod_events.MOD_EVENT_CHANGED,
        mod.id,
        mod.name,
        mod.description,
        mod.public,
    )


@router.post("/resolve-file", summary="Resolve a published mod file")
async def resolve_file(request: Request, mod_id: Id, payload: FileLookup) -> ResolvedFile:
    """Authorize the exact live object again at download time, without counting it twice."""
    await tools.access_mods(request=request, mods_ids=[mod_id])
    async with db.AsyncSessionLocal() as session:
        build = await session.scalar(
            select(B)
            .join(V, V.id == B.version_id)
            .join(Mod, Mod.id == B.mod_id)
            .where(
                Mod.id == mod_id,
                Mod.condition == 0,
                *active(),
                B.file_ref == payload.file_ref,
            )
        )
        if not build or build.file_ref != payload.file_ref:
            missing()
        return ResolvedFile(pack_format=build.pack_format, filename=build.filename)


@router.post("/builds/{build_id}/publish", response_model=BuildRead)
async def publish(request: Request, mod_id: Id, build_id: Id, payload: Publish):
    """Publish a processed draft or restore a withdrawn file in its original release."""
    await require_edit(request, mod_id, "new_version")
    async with db.AsyncSessionLocal() as session:
        mod = await lock_mod(session, mod_id)
        b = await owned(session, B, build_id, mod_id)
        v = await owned(session, V, b.version_id, mod_id)
        if b.status == "published":
            return build_view(b)
        if b.status not in ("draft", "withdrawn") or not b.size_direct:
            invalid("File is not ready to publish.")
        if b.status == "withdrawn":
            if v.version_order is None or not b.published_at:
                invalid("The file has no previous publication.")
            await require_idle_file(session, b)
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
            v.published_at = now
        elif payload.before_version_id:
            invalid("An existing release keeps its position.")
        v.status = "published"
        if b.status == "draft":
            b.published_at = now
        b.status = "published"
        await refresh_card(session, mod)
        await session.commit()
        return build_view(b)


async def _unpublish(session, mod, build, version):
    """Remove a file from public selection and refresh the card in the same transaction."""
    build.status = "withdrawn"
    await session.flush()
    if not await session.scalar(
        select(B.id).where(B.version_id == version.id, B.status == "published").limit(1)
    ):
        version.status = "withdrawn"
    await refresh_card(session, mod)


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
        version = await owned(session, V, b.version_id, mod_id)
        await require_idle_file(session, b)
        await _unpublish(session, mod, b, version)
        await session.commit()
        return build_view(b)


@router.delete(
    "/builds/{build_id}", status_code=204, summary="Permanently delete a mod build"
)
async def delete_build(request: Request, mod_id: Id, build_id: Id) -> Response:
    """Remove an unreferenced file and its metadata. Storage cleanup runs after commit.

    Requires version editing and mod deletion rights. An unfinished transfer must be
    cancelled separately. The last published build cannot be removed.
    """
    access = await require_edit(request, mod_id, "new_version")
    tools.require_access_right(request, access, access.delete)
    async with db.AsyncSessionLocal.begin() as session:
        mod = await lock_mod(session, mod_id)
        b = await owned(session, B, build_id, mod_id)
        if b.status == "staging":
            invalid("Cancel the upload first.", "UPLOAD_IN_PROGRESS")
        version = await owned(session, V, b.version_id, mod_id)
        await require_idle_file(session, b)
        empty = not await session.scalar(
            select(B.id).where(B.version_id == version.id, B.id != b.id).limit(1)
        )
        await require_unreferenced(session, b, version, removing_version=empty)
        if b.status == "published":
            await _unpublish(session, mod, b, version)
        retire_file(session, b.file_ref, b.pack_format)
        await session.delete(b)
        if empty:
            await session.flush()
            await session.delete(version)
    return Response(status_code=204)
