"""Search within the latest published release, always matching a single file."""

from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.orm import aliased

from open_workshop_manager.mods.build_lifecycle import matches_target
from open_workshop_manager.mods.relations import DEPENDENCY_KINDS
from open_workshop_manager.sql_logic.sql_catalog import (
    BuildRelation as R,
    Mod,
    ModBuild as B,
    ModVersion as V,
    relation_tags,
    search_builds as files,
)


def newest_build_first():
    return B.published_at.desc(), B.id.desc()


def entries(mod_id=None):
    """Same projection for a single locked mod, initial backfill and verification."""
    latest = (
        select(V.mod_id, func.max(V.version_order).label("newest"))
        .where(V.status == "published")
        .group_by(V.mod_id)
    )
    if mod_id is not None:
        latest = latest.where(V.mod_id == mod_id)
    current = latest.subquery()
    rank = func.row_number().over(partition_by=B.mod_id, order_by=newest_build_first())
    return (
        select(
            B.mod_id,
            rank.label("priority"),
            B.id.label("build_id"),
            V.version_order,
            B.size_direct,
            B.size_unpacked,
            B.size_torrent,
        )
        .select_from(current)
        .join(V, (V.mod_id == current.c.mod_id) & (V.version_order == current.c.newest))
        .join(B, B.version_id == V.id)
        .where(B.status == "published")
    )


def populate(table, mod_id=None):
    rows = entries(mod_id)
    return table.insert().from_select(rows.selected_columns.keys(), rows)


async def refresh(session, mod_id):
    """Caller holds the mod lock until the publication transaction commits."""
    await session.flush()
    await session.execute(delete(files).where(files.c.mod_id == mod_id))
    await session.execute(populate(files, mod_id))


def incompatible(conflicts, candidate=files):
    """Exclude a file only if some public mod has no compatible variant."""
    other = files.alias()
    public = aliased(Mod)

    def blocks(source, target):
        return (
            select(1)
            .select_from(R)
            .where(
                R.build_id == source.c.build_id,
                R.target_mod_id == target.c.mod_id,
                R.kind == "conflict",
                matches_target(target.c.build_id, target.c.version_order, target),
            )
            .correlate(source, target)
            .exists()
        )

    blocked = (
        select(1)
        .select_from(other)
        .join(public, public.id == other.c.mod_id)
        .where(other.c.mod_id.in_(conflicts), public.public == 0, public.condition == 0)
        .group_by(other.c.mod_id)
        .having(func.min(or_(blocks(candidate, other), blocks(other, candidate))) == 1)
        .correlate(candidate)
    )
    return blocked.exists()


def blocked_builds(conflicts):
    """Start from rules touching the requested mods, not every mod in the catalog."""
    target = aliased(Mod)
    other = files.alias()
    # A conflict with an entire mod needs only proof that the target is public
    # and has a current build. A stub alone cannot make a file incompatible.
    outgoing = (
        select(R.build_id)
        .join(target, target.id == R.target_mod_id)
        .join(other, (other.c.mod_id == target.id) & (other.c.priority == 1))
        .where(
            R.target_mod_id.in_(conflicts),
            R.kind == "conflict",
            target.condition == 0,
            target.public == 0,
        )
    )
    unconditional = and_(
        R.target_build_id.is_(None),
        R.lower_version_id.is_(None),
        R.upper_version_id.is_(None),
        ~select(1).where(relation_tags.c.relation_id == R.id).exists(),
    )
    candidate = files.alias()
    incoming = (
        select(candidate.c.build_id)
        .select_from(other)
        .join(target, target.id == other.c.mod_id)
        .join(R, R.build_id == other.c.build_id)
        .join(candidate, candidate.c.mod_id == R.target_mod_id)
        .where(
            other.c.mod_id.in_(conflicts),
            R.kind == "conflict",
            target.condition == 0,
            target.public == 0,
        )
    )
    # The two directions can block different variants of the same mod.
    # Run the full compatibility test once per affected current file.
    affected = outgoing.where(~unconditional).union(incoming).subquery()
    scoped = (
        select(candidate.c.build_id)
        .join(affected, affected.c.build_id == candidate.c.build_id)
        .where(incompatible(conflicts, candidate))
    )
    blocked = outgoing.where(unconditional).union_all(scoped).subquery()
    return select(blocked.c.build_id)


def matching_builds(
    independent, included, excluded, conflicts, ranges, *, narrow=False
):
    target = aliased(Mod)
    deps = (
        select(R.build_id)
        .join(target, target.id == R.target_mod_id)
        .where(R.kind.in_(DEPENDENCY_KINDS), target.condition == 0, target.public == 0)
    )
    conditions = []
    query = select(files.c.mod_id, files.c.build_id)
    use_reverse_lookup = not narrow
    for column, lo, hi in ranges:
        if lo is not None:
            conditions.append(column >= lo)
        if hi is not None:
            conditions.append(column <= hi)
    if independent:
        conditions.append(files.c.build_id.not_in(deps))
    for groups, positive in ((included, True), (excluded, False)):
        for mode, ids in groups.items():
            if not ids:
                continue
            subset = deps if mode == "any" else deps.where(R.kind == mode)
            if narrow and positive and len(ids) == 2:
                # A pair of lookups lets MySQL start with the rarer dependency.
                # Keep larger sets grouped to bound the number of joins.
                for target_id in sorted(ids):
                    conditions.append(
                        files.c.build_id.in_(subset.where(R.target_mod_id == target_id))
                    )
                continue
            subset = subset.where(R.target_mod_id.in_(sorted(ids)))
            if positive and len(ids) > 1:
                if narrow:
                    subset = subset.where(R.build_id == files.c.build_id).correlate(
                        files
                    )
                subset = subset.group_by(R.build_id).having(
                    func.count(func.distinct(R.target_mod_id)) == len(ids)
                )
            if positive and use_reverse_lookup:
                # A reverse lookup is selective for most dependencies. Collapse
                # repeated references (including scoped rules) before joining.
                by_id = subset.distinct().subquery()
                query = query.join(by_id, by_id.c.build_id == files.c.build_id)
                use_reverse_lookup = False
            else:
                matches = files.c.build_id.in_(subset)
                conditions.append(matches if positive else ~matches)
    if conflicts:
        # A page or a positive dependency filter already restricts candidates.
        if narrow or any(included.values()):
            conditions.append(~incompatible(conflicts))
        else:
            conditions.append(files.c.build_id.not_in(blocked_builds(conflicts)))
    return query.where(*conditions)


def filter_mods(
    stmt, independent, included, excluded, conflicts, ranges=(), *, narrow=False
):
    matches = matching_builds(
        independent, included, excluded, conflicts, ranges, narrow=narrow
    )
    if conflicts and (independent or any(excluded.values())):
        # Keep negative dependency checks local to the current mod. Otherwise
        # MySQL can materialize all dependencies across every game.
        matches = matches.where(files.c.mod_id == Mod.id).correlate(Mod)
    return stmt.where(Mod.id.in_(matches.with_only_columns(files.c.mod_id)))


def chosen_build(independent, included, excluded, conflicts, ranges):
    matches = matching_builds(
        independent, included, excluded, conflicts, ranges, narrow=True
    )
    return (
        matches.with_only_columns(files.c.build_id)
        .where(files.c.mod_id == Mod.id)
        .order_by(files.c.priority)
        .limit(1)
        .correlate(Mod)
        .scalar_subquery()
    )
