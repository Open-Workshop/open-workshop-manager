"""Offline migration for the intermediate, already-versioned MySQL catalog."""

import argparse
import os

from sqlalchemy import create_engine, inspect
from sqlalchemy.engine import make_url

from migration_scripts.mod_versions import count, extend_uploads, restore_uploads, upload_state

MARKER = "replacement_migration_pending"


def columns(c):
    return {col["name"] for col in inspect(c).get_columns("mod_builds")}


def check(c):
    fields = columns(c)
    if (
        "supersedes_id" not in fields
        or "file_replaced_at" in fields
        or upload_state(c)
        or MARKER in inspect(c).get_table_names()
    ):
        raise RuntimeError("Expected the unmodified intermediate build schema.")
    if count(c, "SELECT COUNT(*) FROM upload_jobs WHERE kind='mod_archive' AND status='created'"):
        raise RuntimeError("Finish pending uploads before migrating.")
    if count(c, "SELECT COUNT(*) FROM mod_builds WHERE status='staging'"):
        raise RuntimeError("Resolve staging builds before migrating.")
    return count(c, "SELECT COUNT(*) FROM mod_builds")


def deletion_check(c):
    checks = [
        item for item in inspect(c).get_check_constraints("mod_file_deletions")
        if "archive" in item["sqltext"] and "resource" in item["sqltext"]
    ]
    if len(checks) != 1:
        raise RuntimeError("Unrecognized deletion queue constraints.")
    return checks[0]


def allow_jar(c, enable):
    item = deletion_check(c)
    if ("jar" in item["sqltext"]) == enable:
        return
    name = c.dialect.identifier_preparer.quote(item["name"])
    values = "'archive','resource','jar'" if enable else "'archive','resource'"
    c.exec_driver_sql(
        f"ALTER TABLE mod_file_deletions DROP CHECK {name}, "
        f"ADD CHECK (kind IN ({values}))"
    )


def apply(c):
    check(c)
    deletion_check(c)
    fk, = [
        item for item in inspect(c).get_foreign_keys("mod_builds")
        if item["constrained_columns"] == ["supersedes_id"]
    ]
    name = c.dialect.identifier_preparer.quote(fk["name"])
    # Preserve the old links only for rollback. Already distinct builds keep their IDs.
    c.exec_driver_sql(
        f"CREATE TABLE {MARKER} AS SELECT id, supersedes_id FROM mod_builds"
    )
    extend_uploads(c)
    c.exec_driver_sql("""UPDATE upload_jobs j JOIN mod_builds b ON b.job_id=j.id
        SET j.build_id=b.id,j.request_id=b.request_id,j.filename=b.filename,
            j.pack_format=b.pack_format WHERE j.kind='mod_archive'""")
    c.commit()
    allow_jar(c, True)
    c.exec_driver_sql(
        f"ALTER TABLE mod_builds DROP FOREIGN KEY {name}, "
        "DROP COLUMN supersedes_id, ADD COLUMN file_replaced_at DATETIME NULL"
    )
    verify(c)


def verify(c):
    if (not upload_state(c) or "file_replaced_at" not in columns(c)
            or "supersedes_id" in columns(c)
            or "jar" not in deletion_check(c)["sqltext"]
            or count(c, f"SELECT COUNT(*) FROM {MARKER}") != count(c, "SELECT COUNT(*) FROM mod_builds")
            or count(c, f"SELECT COUNT(*) FROM {MARKER} p LEFT JOIN mod_builds b ON b.id=p.id WHERE b.id IS NULL")
            or count(c, "SELECT COUNT(*) FROM mod_builds WHERE file_replaced_at IS NOT NULL")
            or count(c, """SELECT COUNT(*) FROM upload_jobs j JOIN mod_builds b ON b.job_id=j.id
                WHERE j.kind='mod_archive' AND NOT (j.build_id <=> b.id AND j.request_id <=> b.request_id
                  AND j.filename <=> b.filename AND j.pack_format <=> b.pack_format)""")):
        raise RuntimeError("Build verification failed. Keep the service stopped.")


def rollback(c):
    if MARKER not in inspect(c).get_table_names():
        raise RuntimeError("No replacement migration to roll back.")
    if "file_replaced_at" in columns(c):
        c.exec_driver_sql("""ALTER TABLE mod_builds DROP COLUMN file_replaced_at,
            ADD COLUMN supersedes_id INT NULL,
            ADD FOREIGN KEY (supersedes_id) REFERENCES mod_builds(id) ON DELETE SET NULL""")
    c.exec_driver_sql(f"""UPDATE mod_builds b JOIN {MARKER} p ON p.id=b.id
        SET b.supersedes_id=p.supersedes_id""")
    c.commit()
    allow_jar(c, False)
    if upload_state(c):
        restore_uploads(c)
    c.exec_driver_sql(f"DROP TABLE {MARKER}")


def finalize(c):
    verify(c)
    c.exec_driver_sql(f"DROP TABLE {MARKER}")


if __name__ == "__main__":
    actions = dict(check=check, apply=apply, rollback=rollback, finalize=finalize)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=actions)
    url = make_url(os.environ["OW_OFFLINE_CATALOG_URL"]).set(drivername="mysql+pymysql")
    with create_engine(url).connect() as conn:
        print(actions[parser.parse_args().action](conn))
