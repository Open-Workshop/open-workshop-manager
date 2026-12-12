#!/usr/bin/env python3
"""Check, then optionally create, the durable mod-event outbox table."""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from sqlalchemy import inspect
from sqlalchemy.schema import CreateTable

from open_workshop_manager.sql_logic import sql_catalog as catalog


async def check_and_install(engine, *, apply: bool) -> int:
    if engine.dialect.name != "mysql":
        raise RuntimeError("This migration supports the Manager MySQL database only")
    table = catalog.ModEventOutbox.__table__
    async with engine.begin() as conn:
        exists = await conn.run_sync(lambda sync: inspect(sync).has_table(table.name))
        print(f"mod_event_outbox_present={exists}")
        if not exists and apply:
            await conn.execute(CreateTable(table, if_not_exists=True))
            print("Created mod_event_outbox.")
        elif not exists:
            print("Preview only. Use --apply to create the table.")
    return 0


async def run(apply: bool) -> int:
    try:
        return await check_and_install(catalog.async_engine, apply=apply)
    finally:
        await catalog.async_engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="create the outbox table")
    raise SystemExit(asyncio.run(run(parser.parse_args().apply)))
