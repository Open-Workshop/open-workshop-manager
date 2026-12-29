"""Bounded build selection and validation, shared with modpack publication."""

from __future__ import annotations

import asyncio
from collections import OrderedDict, defaultdict, deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from time import monotonic

from fastapi import APIRouter, Request
from sqlalchemy import select

from open_workshop_manager import standarts
from open_workshop_manager.mods.build_models import BuildReport, CheckBuilds
from open_workshop_manager.mods.solver import Budget, Exhausted, File, solve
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


async def resolve(session, request, payload, budget, authorized_mods=None):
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
        .order_by(V.version_order.desc(), B.id.desc())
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
        rows = [
            r for r, in await read(select(R).where(R.build_id.in_(ids)).order_by(R.id))
        ]
        targets = {r.target_mod_id for r in rows}
        if targets - checked:
            visible.update(await visible_targets(request, targets - checked))
            checked.update(targets)
        tags = await tag_map(
            relation_tags, relation_tags.c.relation_id, [r.id for r in rows]
        )
        boundaries = set()
        pending = set()
        for rule in rows:
            if rule.target_mod_id not in visible:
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
    result["nodes"] = [
        {
            "mod_id": by_id[i].mod_id,
            "build_id": i,
            "version_id": by_id[i].version_id,
            "selected": i in payload.build_ids,
        }
        for i in result["build_ids"]
    ]
    return result


async def check(session, request, payload, *, authorized_mods=None):
    budget = Budget(monotonic() + SECONDS, MAX_STEPS, MAX_ROWS)
    try:
        return await asyncio.wait_for(
            resolve(session, request, payload, budget, authorized_mods), SECONDS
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
