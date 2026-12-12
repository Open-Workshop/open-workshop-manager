#!/usr/bin/env python3
"""Check, then optionally add, the unique index required for account names.

Run without arguments for a read-only check. --apply creates the index only
when names are unique under the database column's actual collation.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from sqlalchemy import text

from open_workshop_manager.sql_logic import sql_account as account


async def check_and_install(engine, *, apply: bool) -> int:
    if engine.dialect.name != "mysql":
        raise RuntimeError("This migration supports the Manager MySQL database only")
    async with engine.connect() as conn:
        result = await conn.execute(text("""
            SELECT COUNT(*) FROM (
                SELECT username FROM accounts GROUP BY username HAVING COUNT(*) > 1
            ) duplicate_names
        """))
        duplicates = int(result.scalar_one())
        result = await conn.execute(text("""
            SELECT INDEX_NAME, NON_UNIQUE, COUNT(*) AS columns_count,
                   SUM(COLUMN_NAME = 'username' AND SUB_PART IS NULL) AS full_username_columns
            FROM information_schema.statistics
            WHERE table_schema = DATABASE() AND table_name = 'accounts'
            GROUP BY INDEX_NAME, NON_UNIQUE
        """))
        indexes = result.mappings().all()
        full_unique_indexes = [
            row["INDEX_NAME"]
            for row in indexes
            if not row["NON_UNIQUE"]
            and row["columns_count"] == 1
            and row["full_username_columns"] == 1
        ]
        exists = "uq_accounts_username" in full_unique_indexes
        reserved = any(row["INDEX_NAME"] == "uq_accounts_username" for row in indexes)

    print(f"duplicate_username_groups={duplicates} unique_index_present={exists}")
    if duplicates:
        print(
            "Resolve duplicate usernames before installing the index; no accounts were modified.",
            file=sys.stderr,
        )
        return 1
    if any(name != "uq_accounts_username" for name in full_unique_indexes):
        print(
            "The username already has a unique index under another name; remove or rename it before continuing.",
            file=sys.stderr,
        )
        return 1
    if exists:
        return 0
    if reserved:
        print(
            "An incompatible index named uq_accounts_username already exists.",
            file=sys.stderr,
        )
        return 1
    if not apply:
        print("Preview only. Use --apply to create the index.")
        return 0
    # MySQL checks uniqueness again atomically while building the index; if a
    # concurrent registration creates a duplicate, the DDL fails unchanged.
    async with engine.begin() as conn:
        await conn.execute(
            text("CREATE UNIQUE INDEX uq_accounts_username ON accounts (username)")
        )
    print("Created uq_accounts_username.")
    return 0


async def run(apply: bool) -> int:
    try:
        return await check_and_install(account.async_engine, apply=apply)
    finally:
        await account.async_engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="create the unique index")
    raise SystemExit(asyncio.run(run(parser.parse_args().apply)))
