"""Offline one-time MySQL 8 migration. See migration_scripts/README.md."""

from __future__ import annotations

import argparse
import os

from sqlalchemy import create_engine, inspect
from sqlalchemy.engine import make_url

from open_workshop_manager.limits import LIMITS
from open_workshop_manager.mods import catalog_search
from open_workshop_manager.sql_logic import sql_catalog as db

TABLES = [
    db.ModVersion.__table__,
    db.ModBuild.__table__,
    db.search_builds,
    db.build_tags,
    db.BuildRelation.__table__,
    db.relation_tags,
    db.ModpackBuildDraft.__table__,
    db.ModFileDeletion.__table__,
]
LINKS = ("unity_mods_dependencies", "unity_mods_conflicts")
MARKER = "mod_versions_migration_pending"
OLD = "modpacks_and_mods"
FILE_COLUMNS = ("size_direct", "size_torrent", "size_unpacked", "date_update_file")
SOURCE = (*LINKS, OLD)
# Existing archive keys are retained as immutable file references.
READY = "`condition`=0 AND size_direct>0 AND game IS NOT NULL"
MIGRATED_FILENAME = """CONCAT(COALESCE(
    NULLIF(TRIM(BOTH '_' FROM REGEXP_REPLACE(m.name,'[^[:alnum:]_-]+','_')), ''),
    CONCAT('mod_',m.id)), '.zip')"""


def count(c, sql):
    return c.exec_driver_sql(sql).scalar_one()


UPLOAD_COLUMNS = {
    "build_id": "INT",
    "request_id": "VARCHAR(64)",
    "filename": "VARCHAR(255)",
    "pack_format": "VARCHAR(16)",
    "previous_ref": "VARCHAR(255)",
}


def upload_state(c):
    schema = inspect(c)
    present = {col["name"] for col in schema.get_columns("upload_jobs")}
    constraints = {i["name"]: i for i in schema.get_indexes("upload_jobs")}
    index = constraints.get("uq_archive_request")
    if not present.intersection(UPLOAD_COLUMNS) and not index:
        return False
    if (
        set(UPLOAD_COLUMNS) <= present
        and index
        and index["unique"]
        and index["column_names"] == ["owner_type", "owner_id", "request_id"]
    ):
        return True
    raise RuntimeError("Unexpected upload_jobs schema. Restore the offline backup.")


def extend_uploads(c):
    columns = [f"ADD COLUMN {name} {typ} NULL" for name, typ in UPLOAD_COLUMNS.items()]
    columns.append("ADD UNIQUE KEY uq_archive_request(owner_type,owner_id,request_id)")
    c.exec_driver_sql("ALTER TABLE upload_jobs " + ", ".join(columns))


def restore_uploads(c):
    changes = ["DROP INDEX uq_archive_request"]
    changes.extend(f"DROP COLUMN {name}" for name in UPLOAD_COLUMNS)
    c.exec_driver_sql("ALTER TABLE upload_jobs " + ", ".join(changes))


def preflight(c):
    upload_state(c)
    names = set(inspect(c).get_table_names())
    if (
        not set(SOURCE) <= names
        or "mods" not in names
        or not set(FILE_COLUMNS)
        <= {col["name"] for col in inspect(c).get_columns("mods")}
        or any(t.name in names for t in TABLES)
        or any(name + "_backup" in names for name in SOURCE)
        or "pack_builds_next" in names
        or MARKER in names
    ):
        raise RuntimeError(
            "Unexpected catalog schema. Check the migration state before running."
        )
    checks = {
        "pending uploads": "SELECT COUNT(*) FROM upload_jobs WHERE kind='mod_archive' AND status='created'",
        "published mods missing file/game": "SELECT COUNT(*) FROM mods WHERE `condition`=0 AND (game IS NULL OR COALESCE(size_direct,0)<=0)",
        "oversized modpacks": f"""SELECT COUNT(*) FROM (
            SELECT modpack_id FROM modpacks_and_mods
            GROUP BY modpack_id HAVING COUNT(*) > {LIMITS.build.members_max}
        ) p""",
        "invalid members": """SELECT COUNT(*) FROM modpacks_and_mods a LEFT JOIN mods m ON a.mod_id=m.id
            LEFT JOIN modpacks p ON p.id=a.modpack_id WHERE m.id IS NULL OR p.id IS NULL
            OR m.`condition`<>0 OR p.game IS NULL OR p.game<>m.game""",
    }
    for table, target in zip(LINKS, ("dependence", "conflict")):
        checks[
            table
        ] = f"""SELECT COUNT(*) FROM {table} l LEFT JOIN mods a ON l.mod_id=a.id
            LEFT JOIN mods b ON l.{target}=b.id WHERE a.id IS NULL OR b.id IS NULL OR a.id=b.id
            OR a.game<>b.game OR a.`condition`<>0 OR b.`condition`<>0"""
    for table, fields in zip(
        SOURCE, ("mod_id,dependence", "mod_id,conflict", "modpack_id,mod_id")
    ):
        checks[table + " duplicates"] = (
            f"SELECT COUNT(*) FROM (SELECT {fields} FROM {table} GROUP BY {fields} HAVING COUNT(*)>1) d"
        )
    for label, q in checks.items():
        bad = count(c, q)
        if bad:
            raise RuntimeError(f"{label}: {bad}. Resolve before migration.")
    return {
        "versions": count(c, "SELECT COUNT(*) FROM mods WHERE " + READY),
        "relations": sum(count(c, f"SELECT COUNT(*) FROM {name}") for name in LINKS),
        "members": count(c, "SELECT COUNT(*) FROM modpacks_and_mods"),
    }


def verify(c, *, swapped):
    if not upload_state(c):
        raise RuntimeError("Missing build upload fields.")
    """Match every old key, file and link before switching or discarding backups."""
    suffix = "_backup" if swapped else ""
    members = OLD if swapped else "pack_builds_next"
    dependencies, conflicts, packs = (t + suffix for t in SOURCE)
    ready = f"(SELECT * FROM mods WHERE {READY})"
    for table, source in (
        ("mod_versions", ready + " m"),
        ("mod_builds", ready + " m"),
        ("mod_search_builds", ready + " m"),
        (
            "mod_build_relations",
            f"(SELECT mod_id FROM {dependencies} UNION ALL SELECT mod_id FROM {conflicts}) r",
        ),
        (members, packs),
    ):
        if count(c, f"SELECT COUNT(*) FROM {table}") != count(
            c, f"SELECT COUNT(*) FROM {source}"
        ):
            raise RuntimeError(f"Mismatch in {table}")
    checks = {
        "files": f"""SELECT COUNT(*) FROM {ready} m
            LEFT JOIN mod_versions v ON v.id=m.id AND v.mod_id=m.id
            LEFT JOIN mod_builds b ON b.id=m.id AND b.version_id=v.id AND b.mod_id=m.id
            LEFT JOIN mod_search_builds s ON s.build_id=b.id AND s.mod_id=m.id
            WHERE v.id IS NULL OR b.id IS NULL OR v.version_order<>1
            OR s.build_id IS NULL OR s.priority<>1 OR s.version_order<>1
            OR NOT (s.size_direct <=> b.size_direct AND s.size_torrent <=> b.size_torrent
                    AND s.size_unpacked <=> b.size_unpacked)
            OR v.status<>'published' OR b.status<>'published'
            OR NOT (b.published_at <=> COALESCE(m.date_update_file,m.date_creation))
            OR NOT (v.published_at <=> b.published_at)
            OR BINARY b.file_ref<>BINARY CONCAT('mods/',m.id,'/main.zip')
            OR BINARY b.filename<>BINARY {MIGRATED_FILENAME}
            OR NOT (m.size_direct <=> b.size_direct AND m.size_torrent <=> b.size_torrent
                    AND m.size_unpacked <=> b.size_unpacked)""",
        "dependencies": f"""SELECT COUNT(*) FROM {dependencies} d
            LEFT JOIN mod_build_relations r ON r.build_id=d.mod_id AND r.target_mod_id=d.dependence
            AND r.kind=IF(d.optional,'optional','required') WHERE r.id IS NULL""",
        "conflicts": f"""SELECT COUNT(*) FROM {conflicts} d
            LEFT JOIN mod_build_relations r ON r.build_id=d.mod_id AND r.target_mod_id=d.conflict
            AND r.kind='conflict' WHERE r.id IS NULL""",
        "members": f"""SELECT COUNT(*) FROM {packs} a LEFT JOIN {members} b
            ON a.modpack_id=b.modpack_id AND a.mod_id=b.mod_id
            WHERE b.build_id IS NULL OR b.build_id<>a.mod_id
            OR NOT (a.sort_order <=> b.sort_order AND a.auto_added <=> b.auto_added)""",
    }
    for label, sql in checks.items():
        if count(c, sql):
            raise RuntimeError(f"Migration mismatch: {label}")


def migrate(c, *, apply=False):
    expected = preflight(c)
    if not apply:
        return expected
    # DDL commits implicitly. Only this migration may authorize cleanup of
    # partially created tables if the process stops before the atomic rename.
    c.exec_driver_sql(f"CREATE TABLE {MARKER} (id INT PRIMARY KEY)")
    if not upload_state(c):
        c.exec_driver_sql(f"INSERT INTO {MARKER} (id) VALUES (2)")
        c.commit()
        extend_uploads(c)
    if "composition_revision" not in {col["name"] for col in inspect(c).get_columns("modpacks")}:
        c.exec_driver_sql(f"INSERT INTO {MARKER} (id) VALUES (3)")
        c.commit()
        c.exec_driver_sql("ALTER TABLE modpacks ADD composition_revision INT NOT NULL DEFAULT 0")
    for table in TABLES:
        table.create(c)
    # CREATE LIKE does not copy foreign keys. Add them explicitly before the swap.
    c.exec_driver_sql("CREATE TABLE pack_builds_next LIKE modpacks_and_mods")
    if "checked_revision" not in {col["name"] for col in inspect(c).get_columns("pack_builds_next")}:
        c.exec_driver_sql("ALTER TABLE pack_builds_next ADD checked_revision INT NULL")
    c.exec_driver_sql("""ALTER TABLE pack_builds_next ADD build_id INT NOT NULL,
        ADD FOREIGN KEY (mod_id) REFERENCES mods(id) ON DELETE CASCADE,
        ADD FOREIGN KEY (modpack_id) REFERENCES modpacks(id) ON DELETE CASCADE,
        ADD FOREIGN KEY (build_id,mod_id) REFERENCES mod_builds(id,mod_id)""")
    c.exec_driver_sql("""INSERT INTO mod_versions
        (id,mod_id,game_id,name,request_id,version_order,status,published_at)
        SELECT id,id,game,'Без номера','migration',1,'published',COALESCE(date_update_file,date_creation)
        FROM mods WHERE """ + READY)
    c.exec_driver_sql(f"""INSERT INTO mod_builds
        (id,mod_id,version_id,game_id,request_id,file_ref,filename,pack_format,status,published_at,
         size_direct,size_torrent,size_unpacked)
        SELECT id,id,id,game,'migration',CONCAT('mods/',id,'/main.zip'),{MIGRATED_FILENAME},'unknown','published',
               COALESCE(date_update_file,date_creation),size_direct,size_torrent,size_unpacked
        FROM mods m WHERE """ + READY)
    c.exec_driver_sql(
        """INSERT INTO mod_build_relations (build_id,mod_id,game_id,target_mod_id,kind)
        SELECT d.mod_id,d.mod_id,m.game,d.dependence,IF(d.optional,'optional','required')
        FROM unity_mods_dependencies d JOIN mods m ON d.mod_id=m.id
        UNION ALL SELECT d.mod_id,d.mod_id,m.game,d.conflict,'conflict'
        FROM unity_mods_conflicts d JOIN mods m ON d.mod_id=m.id"""
    )
    c.exec_driver_sql(
        """INSERT INTO pack_builds_next(modpack_id,mod_id,sort_order,auto_added,build_id)
        SELECT modpack_id,mod_id,sort_order,auto_added,mod_id FROM modpacks_and_mods"""
    )
    c.execute(catalog_search.populate(db.search_builds))
    verify(c, swapped=False)
    c.commit()
    c.exec_driver_sql(
        "RENAME TABLE "
        + ", ".join(
            [f"{t} TO {t}_backup" for t in SOURCE]
            + ["pack_builds_next TO modpacks_and_mods"]
        )
    )
    return expected


def finalize(c):
    """Remove backup tables only after validation and an external backup."""
    names = set(inspect(c).get_table_names())
    if (
        MARKER not in names
        or not all(t + "_backup" in names for t in SOURCE)
        or not all(t.name in names for t in TABLES)
        or "build_id" not in {col["name"] for col in inspect(c).get_columns(OLD)}
    ):
        raise RuntimeError("Expected a complete migration with backup tables.")
    # Keep the original file columns throughout apply/rollback. MySQL commits
    # the ALTER separately. Mark a verified cutover so finalize can resume if
    # the process stops between dropping those columns and dropping backups.
    remaining = set(FILE_COLUMNS) & {
        col["name"] for col in inspect(c).get_columns("mods")
    }
    if remaining == set(FILE_COLUMNS):
        verify(c, swapped=True)
        drops = [f"DROP COLUMN {name}" for name in FILE_COLUMNS]
        if any(
            i["name"] == "ix_mods_feed_bounds" for i in inspect(c).get_indexes("mods")
        ):
            drops.insert(0, "DROP INDEX ix_mods_feed_bounds")
        c.exec_driver_sql(f"REPLACE INTO {MARKER} (id) VALUES (1)")
        c.exec_driver_sql("ALTER TABLE mods " + ", ".join(drops))
    elif remaining or not count(c, f"SELECT COUNT(*) FROM {MARKER} WHERE id=1"):
        raise RuntimeError("Unexpected file metadata state. Restore the backup.")
    c.exec_driver_sql(
        "DROP TABLE " + ", ".join([MARKER] + [t + "_backup" for t in SOURCE])
    )


def rollback(c):
    names = set(inspect(c).get_table_names())
    if MARKER not in names:
        raise RuntimeError("No matching rollback state.")
    if not set(FILE_COLUMNS) <= {col["name"] for col in inspect(c).get_columns("mods")}:
        raise RuntimeError(
            "Finalization started. Resume finalize or restore the backup."
        )
    if all(t + "_backup" in names for t in SOURCE):
        c.exec_driver_sql(
            "RENAME TABLE modpacks_and_mods TO pack_builds_next, "
            + ", ".join(f"{t}_backup TO {t}" for t in SOURCE)
        )
    elif not set(SOURCE) <= names or "build_id" in [
        col["name"] for col in inspect(c).get_columns(OLD)
    ]:
        raise RuntimeError("No matching rollback state.")
    c.exec_driver_sql("DROP TABLE IF EXISTS pack_builds_next")
    for table in reversed(TABLES):
        table.drop(c, checkfirst=True)
    if count(c, f"SELECT COUNT(*) FROM {MARKER} WHERE id=3") and "composition_revision" in {
        col["name"] for col in inspect(c).get_columns("modpacks")
    }:
        c.exec_driver_sql("ALTER TABLE modpacks DROP COLUMN composition_revision")
    if count(c, f"SELECT COUNT(*) FROM {MARKER} WHERE id=2") and upload_state(c):
        restore_uploads(c)
    c.exec_driver_sql(f"DROP TABLE {MARKER}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("check", "apply", "rollback", "finalize"))
    args = parser.parse_args()
    url = make_url(os.environ["OW_OFFLINE_CATALOG_URL"]).set(drivername="mysql+pymysql")
    with create_engine(url).connect() as conn:
        if args.action == "rollback":
            rollback(conn)
        elif args.action == "finalize":
            finalize(conn)
        else:
            print(migrate(conn, apply=args.action == "apply"))
