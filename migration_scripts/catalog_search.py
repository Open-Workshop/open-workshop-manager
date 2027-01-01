"""Offline search index backfill for a database that already has versioned builds."""

from __future__ import annotations

import argparse
import os

from sqlalchemy import MetaData, create_engine, func, inspect, select
from sqlalchemy.engine import make_url

from open_workshop_manager.mods.catalog_search import entries, populate
from open_workshop_manager.sql_logic.sql_catalog import search_builds

LIVE = search_builds.name
NEXT = LIVE + "_next"


def check(c):
    names = set(inspect(c).get_table_names())
    if (
        not {"mod_builds", "mod_versions"} <= names
        or {
            "replacement_migration_pending",
            "mod_versions_migration_pending",
        }
        & names
    ):
        raise RuntimeError("Finish the build migrations first.")
    if "file_replaced_at" not in {
        x["name"] for x in inspect(c).get_columns("mod_builds")
    }:
        raise RuntimeError("Finish build_replacement first.")
    mismatch = c.exec_driver_sql("""
        SELECT COUNT(*) FROM mod_versions v
        WHERE (v.status='published') <> EXISTS (
            SELECT 1 FROM mod_builds b WHERE b.version_id=v.id AND b.status='published'
        )""").scalar_one()
    if mismatch:
        raise RuntimeError(f"Invalid publication state for {mismatch} versions.")
    return c.scalar(select(func.count()).select_from(entries().subquery()))


def verify(c, table=search_builds):
    expected = entries().subquery()
    total = c.scalar(select(func.count()).select_from(table))
    matching = c.scalar(
        select(func.count())
        .select_from(expected)
        .join(table, table.c.build_id == expected.c.build_id)
        .where(
            *(table.c[k].is_not_distinct_from(expected.c[k]) for k in table.c.keys())
        )
    )
    if total != matching or total != check(c):
        raise RuntimeError(
            f"Invalid catalog index: {matching} correct rows out of {total}."
        )
    return total


def apply(c):
    names = set(inspect(c).get_table_names())
    if {LIVE, NEXT} & names:
        raise RuntimeError("Search index already exists. Verify or roll back first.")
    check(c)
    # MySQL DDL commits implicitly. Only expose the new table after it is complete.
    schema = MetaData()
    search_builds.metadata.tables["mod_builds"].to_metadata(schema)
    staged = search_builds.to_metadata(schema, name=NEXT)
    staged.create(c)
    c.execute(populate(staged))
    total = verify(c, staged)
    c.commit()
    c.exec_driver_sql(f"RENAME TABLE {NEXT} TO {LIVE}")
    return total


def rollback(c):
    names = {LIVE, NEXT}.intersection(inspect(c).get_table_names())
    if len(names) != 1:
        raise RuntimeError("Expected exactly one catalog search index.")
    table = names.pop()
    if set(search_builds.c.keys()) != {
        x["name"] for x in inspect(c).get_columns(table)
    }:
        raise RuntimeError("Refusing to remove an unknown table.")
    c.exec_driver_sql(f"DROP TABLE {table}")


if __name__ == "__main__":
    actions = dict(check=check, apply=apply, verify=verify, rollback=rollback)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=actions)
    action = actions[parser.parse_args().action]
    url = make_url(os.environ["OW_OFFLINE_CATALOG_URL"]).set(drivername="mysql+pymysql")
    with create_engine(url).connect() as conn:
        result = action(conn)
        if result is not None:
            print(result)
