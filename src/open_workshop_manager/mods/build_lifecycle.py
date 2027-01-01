"""Guard irreversible file operations under the target mod's write lock."""

from sqlalchemy import and_, func, literal, or_, select

from open_workshop_manager import standarts
from open_workshop_manager.mods.relations import DEPENDENCY_KINDS
from open_workshop_manager.sql_logic import sql_catalog as db
from open_workshop_manager.sql_logic.sql_catalog import BuildRelation as R
from open_workshop_manager.sql_logic.sql_catalog import ModBuild as B
from open_workshop_manager.sql_logic.sql_catalog import ModVersion as V


def matches_target(build_id, order, *scope):
    """Match one rule against a file of the target mod, including all required tags."""

    def boundary(key):
        return select(V.version_order).where(V.id == key).correlate(R).scalar_subquery()

    lo, hi = boundary(R.lower_version_id), boundary(R.upper_version_id)
    tags, assigned = db.relation_tags, db.build_tags
    missing_tag = (
        select(1)
        .select_from(tags)
        .where(
            tags.c.relation_id == R.id,
            ~select(1)
            .select_from(assigned)
            .where(assigned.c.build_id == build_id, assigned.c.tag_id == tags.c.tag_id)
            .correlate(tags, *scope)
            .exists(),
        )
        .correlate(R, *scope)
        .exists()
    )
    return and_(
        or_(R.target_build_id.is_(None), R.target_build_id == build_id),
        or_(
            R.lower_version_id.is_(None),
            order > lo,
            and_(R.lower_inclusive, order == lo),
        ),
        or_(
            R.upper_version_id.is_(None),
            order < hi,
            and_(R.upper_inclusive, order == hi),
        ),
        ~missing_tag,
    )


async def require_idle_file(session, build):
    """Uploads take the same mod lock before creating or committing a replacement."""
    job = db.UploadJob
    if await session.scalar(
        select(job.id)
        .where(
            job.owner_type == "mod",
            job.owner_id == build.mod_id,
            job.kind == "mod_archive",
            job.build_id == build.id,
            job.mode == "replace",
            job.previous_ref == build.file_ref,
            job.status == "created",
        )
        .limit(1)
    ):
        raise standarts.ConflictError(
            code="UPLOAD_IN_PROGRESS", detail="Wait for the replacement to finish."
        )


async def require_unreferenced(session, build, version, *, removing_version):
    """Do not resolve other people's pins, rewrite rules, or expose private owners."""
    pins = db.modpacks_and_mods.c
    draft = db.ModpackBuildDraft
    if await session.scalar(
        select(pins.modpack_id).where(pins.build_id == build.id).limit(1)
    ) or await session.scalar(
        select(draft.modpack_id)
        .where(
            func.json_contains(
                draft.items, func.json_object("build_id", build.id), "$.items"
            )
            == 1
        )
        .limit(1)
    ):
        raise standarts.ConflictError(
            code="BUILD_PINNED", detail="A modpack uses this build."
        )

    # Direct references include optional dependencies and conflicts. A version
    # boundary is a permanent ID, even when it is an exclusive bound.
    references = [R.target_build_id == build.id]
    if removing_version:
        references.extend(
            [R.lower_version_id == version.id, R.upper_version_id == version.id]
        )
    if await session.scalar(
        select(R.id).where(R.target_mod_id == build.mod_id, or_(*references)).limit(1)
    ):
        raise standarts.ConflictError(
            code="BUILD_REFERENCED",
            detail="A build rule references this file or version.",
        )

    if build.status == "draft":
        return
    # A range or tag selector is not a foreign key. Check that deleting a
    # matching file leaves a published alternative for the same dependency.
    alternative = (
        select(B.id)
        .join(V, V.id == B.version_id)
        .where(
            B.mod_id == build.mod_id,
            B.id != build.id,
            B.status == "published",
            V.status == "published",
            matches_target(B.id, V.version_order, B),
        )
        .correlate(R)
        .exists()
    )
    if await session.scalar(
        select(R.id)
        .where(
            R.target_mod_id == build.mod_id,
            R.target_build_id.is_(None),
            R.kind.in_(DEPENDENCY_KINDS),
            matches_target(literal(build.id), literal(version.version_order)),
            ~alternative,
        )
        .limit(1)
    ):
        raise standarts.ConflictError(
            code="BUILD_DEPENDENCY",
            detail="No other published file matches a dependency.",
        )
