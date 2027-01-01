"""Bounded build selection and validation, shared with modpack publication."""

from __future__ import annotations

import asyncio
from collections import OrderedDict, defaultdict, deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from time import monotonic

from fastapi import APIRouter, Request
from sqlalchemy import or_, select, tuple_

from open_workshop_manager import standarts
from open_workshop_manager.mods.build_models import BuildReport, CheckBuilds
from open_workshop_manager.mods.solver import Budget, Exhausted, File, solve
from open_workshop_manager.mods.tag_serialization import serialize_tag
from open_workshop_manager.mods.catalog_search import newest_build_first
from open_workshop_manager.mods.versions import (
    BUILD_ERRORS,
    active,
    invalid,
    missing,
    visible_targets,
)
from open_workshop_manager.sql_logic import sql_account as account
from open_workshop_manager.sql_logic import sql_catalog as catalog
from open_workshop_manager.sql_logic.sql_catalog import BuildRelation as R
from open_workshop_manager.sql_logic.sql_catalog import ModBuild as B
from open_workshop_manager.sql_logic.sql_catalog import ModVersion as V
from open_workshop_manager.sql_logic.sql_catalog import (
    build_tags,
    relation_tags,
)

CHECK_ERRORS = {
    **BUILD_ERRORS,
    429: standarts.response_spec(
        standarts.build_problem(429, code="BUILD_CHECK_BUSY"),
        "Build check capacity reached. Retry after the indicated delay.",
    ),
}
router = APIRouter(tags=["Build"], responses=CHECK_ERRORS)

# Per worker. Refuse excess work rather than accumulating a queue of requests.
MAX_ACTIVE = 4
MAX_PER_MINUTE = 60
MAX_ROWS = 50_000
MAX_STEPS = 500_000
SECONDS = 8
ClientKey = tuple[str, int | str]
_recent: OrderedDict[ClientKey, deque[float]] = OrderedDict()
_running: defaultdict[ClientKey, int] = defaultdict(int)


@asynccontextmanager
async def admission(request: Request) -> AsyncIterator[None]:
    identity = await account.check_access(request=request)
    key: ClientKey = (
        ("account", identity.owner_id)
        if identity and not isinstance(identity, bool) and identity.authenticated
        else ("guest", request.client.host if request.client else "")
    )
    now = monotonic()
    history = _recent.setdefault(key, deque())
    _recent.move_to_end(key)
    if len(_recent) > 4096:
        _recent.popitem(last=False)
    while history and history[0] < now - 60:
        history.popleft()
    if (
        len(history) >= MAX_PER_MINUTE
        or sum(_running.values()) >= MAX_ACTIVE
        or _running.get(key, 0) >= 2
    ):
        raise standarts.StandardAPIError(
            status_code=429,
            title="Too Many Requests",
            code="BUILD_CHECK_BUSY",
            detail="Build check capacity reached.",
            headers={"Retry-After": "2"},
        )
    history.append(now)
    _running[key] += 1
    try:
        yield
    finally:
        _running[key] -= 1
        if not _running[key]:
            del _running[key]


def separate_requirements(build_ids):
    """Only unconditional requirements on published, fileless cards are external."""
    mod = catalog.Mod
    return (
        select(R.id, R.build_id, mod.id, mod.name)
        .join(mod, mod.id == R.target_mod_id)
        .where(
            R.build_id.in_(build_ids), R.kind == "required",
            R.target_build_id.is_(None), R.any_of_group_id.is_(None),
            R.lower_version_id.is_(None), R.upper_version_id.is_(None),
            ~select(relation_tags.c.relation_id).where(relation_tags.c.relation_id == R.id).exists(),
            mod.condition == 0,
            ~select(B.id).where(B.mod_id == mod.id, B.status == "published").exists(),
        )
    )


async def resolve(session, request, payload, budget, authorized_mods=None, affected=None):
    async def read(query):
        budget.spend()
        rows = (await session.execute(query.limit(budget.rows + 1))).all()
        budget.spend(rows=len(rows))
        return rows

    async def tag_map(table, column, ids):
        result = defaultdict(set)
        if ids:
            for owner, tag in await read(
                select(column, table.c.tag_id).where(column.in_(ids))
            ):
                result[owner].add(tag)
        return result

    base = (
        select(B.id, B.mod_id, B.version_id, V.version_order)
        .join(V, V.id == B.version_id)
        .where(B.game_id == payload.game_id, *active())
        .order_by(V.version_order.desc(), *newest_build_first())
    )
    pins = (
        await read(base.where(B.id.in_(payload.build_ids))) if payload.build_ids else []
    )
    if len(pins) != len(payload.build_ids):
        missing()
    roots = {mid for _, mid, _, _ in pins}
    all_ids = roots.union(payload.mod_ids)
    if authorized_mods is not None and all_ids != authorized_mods:
        missing()
    if authorized_mods is None and await visible_targets(request, all_ids) != all_ids:
        missing()
    if len(roots) != len(pins) or roots.intersection(payload.mod_ids):
        invalid("Select one file per mod.")
    roots.update(payload.mod_ids)
    candidates = defaultdict(list)
    by_id = {}
    bounds = {}
    rules = defaultdict(list)
    visible = set(roots)
    separate = defaultdict(dict)
    checked = set(roots)
    expanded = set(roots)
    pending = set(payload.mod_ids)
    batch = pins
    while batch or pending:
        if pending:
            batch = batch + await read(base.where(B.mod_id.in_(pending)))
        ids = [row[0] for row in batch]
        tags = await tag_map(build_tags, build_tags.c.build_id, ids)
        for bid, mid, vid, pos in batch:
            file = File(bid, mid, vid, pos, frozenset(tags[bid]))
            candidates[mid].append(file)
            by_id[bid] = file
        query = select(R).where(R.build_id.in_(ids))
        if not payload.resolve and not payload.mod_ids:
            # Absent optional/conflicting targets cannot affect a fixed selection.
            query = query.where(or_(R.kind == "required", R.target_mod_id.in_(roots)))
            if affected is not None:
                # A previously hidden required dependency may now be visible.
                # Revalidate its group as a unit, including unchanged alternatives.
                touched = or_(
                    R.target_mod_id.in_(affected),
                    (R.kind == "required") & R.target_mod_id.not_in(roots),
                )
                groups = select(R.build_id, R.any_of_group_id).where(
                    R.build_id.in_(ids), R.any_of_group_id.is_not(None), touched
                ).correlate(None)
                query = query.where(or_(
                    R.build_id.in_([bid for bid, mid, *_ in batch if mid in affected]),
                    touched, tuple_(R.build_id, R.any_of_group_id).in_(groups),
                ))
        rows = [r for r, in await read(query.order_by(R.id))]
        targets = {r.target_mod_id for r in rows}
        if targets - checked:
            visible.update(await visible_targets(request, targets - checked))
            checked.update(targets)
        tags = await tag_map(
            relation_tags, relation_tags.c.relation_id, [r.id for r in rows]
        )
        external = {}
        if any(r.kind == "required" and r.target_mod_id in visible for r in rows):
            external = {rid: name for rid, _, _, name in await read(separate_requirements(ids))}
        boundaries = set()
        pending = set()
        for rule in rows:
            if rule.target_mod_id not in visible:
                continue
            if rule.id in external:
                separate[rule.build_id][rule.target_mod_id] = external[rule.id]
                continue
            rule.tags = frozenset(tags[rule.id])
            rules[rule.build_id].append(rule)
            boundaries.update(
                id_ for id_ in (rule.lower_version_id, rule.upper_version_id) if id_
            )
            if (
                payload.resolve
                and rule.kind == "required"
                and rule.target_mod_id not in expanded
            ):
                pending.add(rule.target_mod_id)
        if boundaries:
            bounds.update(
                await read(select(V.id, V.version_order).where(V.id.in_(boundaries)))
            )
        expanded.update(pending)
        batch = []
    result = await asyncio.to_thread(
        solve,
        [by_id[i] for i in payload.build_ids],
        payload.mod_ids,
        candidates,
        rules,
        bounds,
        resolve=payload.resolve,
        sort=payload.sort,
        budget=budget,
    )
    for bid in result["build_ids"]:
        for mid, name in separate[bid].items():
            result["warnings"].append({
                "code": "INSTALL_SEPARATELY", "build_id": bid, "target_mod_id": mid, "name": name,
            })
    metadata = {
        bid: dict(filename=name, version_name=version, size_direct=size)
        for bid, name, size, version in await read(
            select(B.id, B.filename, B.size_direct, V.name)
            .join(V, V.id == B.version_id)
            .where(B.id.in_(result["build_ids"]))
        )
    } if result["build_ids"] else {}
    result["nodes"] = [
        {
            "mod_id": by_id[i].mod_id,
            "build_id": i,
            "version_id": by_id[i].version_id,
            "tag_ids": sorted(by_id[i].tags),
            "selected": i in payload.build_ids,
            **metadata[i],
        }
        for i in result["build_ids"]
    ]
    # Resolve each label only once, and only for the visible files in the result.
    # Internal checks on save do not render a graph.
    if authorized_mods is None:
        tag_ids = {tag for bid in result["build_ids"] for tag in by_id[bid].tags}
        if tag_ids:
            tags = await read(
                select(catalog.Tag)
                .where(catalog.Tag.game_id == payload.game_id, catalog.Tag.id.in_(tag_ids))
                .order_by(catalog.Tag.id)
            )
            result["tags"] = [serialize_tag(tag) for (tag,) in tags]
    return result


async def check(session, request, payload, *, authorized_mods=None, affected=None):
    budget = Budget(monotonic() + SECONDS, MAX_STEPS, MAX_ROWS)
    try:
        return await asyncio.wait_for(
            resolve(session, request, payload, budget, authorized_mods, affected), SECONDS
        )
    except asyncio.CancelledError:
        budget.deadline = 0
        raise
    except (Exhausted, asyncio.TimeoutError):
        return {
            "status": "incomplete",
            "code": "BUILD_CHECK_LIMIT",
            "errors": [],
            "warnings": [],
        }


@router.post(
    "/mods/build/check", response_model=BuildReport, response_model_exclude_unset=True
)
async def check_builds(request: Request, payload: CheckBuilds):
    """Check exact files, optionally resolve missing dependencies and suggest a stable order. Never writes the selection."""
    async with admission(request), catalog.AsyncSessionLocal() as session:
        return await check(session, request, payload)
