#!/usr/bin/env python3
"""Preview or install the game deletion state in the catalog database."""
import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from sqlalchemy import inspect, text
from open_workshop_manager.sql_logic import sql_catalog as catalog


async def check_and_install(engine, *, apply: bool) -> None:
    if engine.dialect.name != "mysql":
        raise RuntimeError("This migration supports the Manager MySQL database only")
    async with engine.begin() as conn:
        columns = await conn.run_sync(lambda c: {x["name"] for x in inspect(c).get_columns("games")})
        indexes = await conn.run_sync(lambda c: {x["name"] for x in inspect(c).get_indexes("games")})
        additions = []
        if "condition" not in columns:
            additions.append("ADD COLUMN `condition` INT NOT NULL DEFAULT 0")
        if "deletion_retry_at" not in columns:
            additions.append("ADD COLUMN `deletion_retry_at` DATETIME NULL")
        if "ix_games_deletion_queue" not in indexes:
            additions.append("ADD INDEX `ix_games_deletion_queue` (`condition`, `deletion_retry_at`, `id`)")
        print("Required changes: " + (", ".join(additions) or "none"))
        if additions and apply:
            await conn.execute(text("ALTER TABLE `games` " + ", ".join(additions)))
        elif additions:
            print("Preview only; use --apply to modify the database.")


async def main(apply: bool) -> None:
    try:
        await check_and_install(catalog.async_engine, apply=apply)
    finally:
        await catalog.async_engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    asyncio.run(main(parser.parse_args().apply))
