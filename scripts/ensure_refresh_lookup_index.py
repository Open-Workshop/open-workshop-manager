#!/usr/bin/env python3
"""Check, then optionally create the MySQL index used to refresh sessions."""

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
            SELECT INDEX_NAME, SEQ_IN_INDEX, COLUMN_NAME, SUB_PART, INDEX_TYPE
            FROM information_schema.statistics
            WHERE table_schema=DATABASE() AND table_name='sessions'
        """))
        rows = result.mappings().all()
    suitable = any(
        row["SEQ_IN_INDEX"] == 1
        and row["COLUMN_NAME"] == "refresh_token"
        and row["INDEX_TYPE"] == "BTREE"
        and (row["SUB_PART"] is None or row["SUB_PART"] >= 72)
        for row in rows
    )
    print(f"refresh_lookup_index_present={suitable}")
    if suitable:
        return 0
    if any(row["INDEX_NAME"] == "ix_sessions_refresh_broken" for row in rows):
        print(
            "An incompatible index named ix_sessions_refresh_broken already exists.",
            file=sys.stderr,
        )
        return 1
    if not apply:
        print("Preview only. Use --apply to create the index.")
        return 0
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "CREATE INDEX ix_sessions_refresh_broken ON sessions (refresh_token(72), broken(16))"
            )
        )
    print("Created ix_sessions_refresh_broken.")
    return 0


async def run(apply: bool) -> int:
    try:
        return await check_and_install(account.async_engine, apply=apply)
    finally:
        await account.async_engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="create the lookup index")
    raise SystemExit(asyncio.run(run(parser.parse_args().apply)))
