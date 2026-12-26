"""Check and backfill the source names. Stop tag writers before --apply."""

from __future__ import annotations

import argparse
import asyncio
import csv
import os
from pathlib import Path

from sqlalchemy import inspect, select, text
from sqlalchemy.ext.asyncio import create_async_engine

from open_workshop_manager.mods.tag_names import LANGUAGES, name_rows
from open_workshop_manager.sql_logic.sql_catalog import TagTranslation


def source_languages(path: Path):
    result = {}
    with path.open(encoding="utf-8-sig", newline="") as file:
        for game, kind, ident, language, name in csv.reader(file, delimiter="\t"):
            if game == "game_id":
                continue
            key = (int(game), kind, int(ident), name)
            if language not in (*LANGUAGES, "all") or key in result:
                raise ValueError(f"Invalid or duplicate classification: {key}")
            result[key] = language
    return result


async def migrate(conn, apply: bool, path: Path):
    mapping = source_languages(path)
    table = TagTranslation.__table__
    exists = await conn.run_sync(lambda c: inspect(c).has_table(table.name))
    existing = {}
    if exists:
        for row in (await conn.execute(select(table))).mappings():
            existing[(row["tag_id"], row["group_id"], row["language"])] = row
    entries = []
    errors = []
    seen = {}
    parents = {}
    for parent, kind in (("tags", "tag"), ("tag_groups", "group")):
        columns = await conn.run_sync(lambda c: inspect(c).get_columns(parent))
        column = next((c for c in columns if c["name"] == "language"), None)
        parents[parent] = column
        source = "language" if column else "NULL"
        owners = await conn.execute(
            text(f"SELECT game_id, id, name, {source} FROM {parent}")
        )
        for game, ident, name, stored in owners:
            key = (game, kind, ident, name)
            language = stored or mapping.get(key)
            if language not in (*LANGUAGES, "all") or not (name or "").strip():
                errors.append(f"Missing classification or name: {key}")
                continue
            tag, group = (ident, None) if kind == "tag" else (None, ident)
            row = name_rows(language, name, {})[0]
            bucket = seen.setdefault((game, row["normalized_text"]), {})
            if language in bucket or "all" in bucket or language == "all" and bucket:
                errors.append(f"Conflicting source: {bucket} and {key}")
            bucket[language] = key
            old = existing.get((tag, group, language))
            if old:
                if any(old[k] != v for k, v in row.items()):
                    errors.append(f"Stale index: {key}")
            else:
                entries.append(dict(game_id=game, tag_id=tag, group_id=group, **row))
    if errors:
        raise ValueError("\n".join(errors))

    print(f"Source names to index: {len(entries)}")
    if not apply:
        return
    for parent, column in parents.items():
        if not column:
            await conn.execute(
                text(f"ALTER TABLE {parent} ADD COLUMN language VARCHAR(3) NULL")
            )
    if not exists:
        await conn.run_sync(table.create)
    if entries:
        await conn.execute(table.insert(), entries)
    for parent, column in parents.items():
        if column and not column["nullable"]:
            continue
        fk = "tag_id" if parent == "tags" else "group_id"
        await conn.execute(
            text(
                f"UPDATE {parent} p JOIN tag_translations t ON t.{fk} = p.id "
                "SET p.language = t.language WHERE p.language IS NULL"
            )
        )
        await conn.execute(
            text(
                f"ALTER TABLE {parent} MODIFY language VARCHAR(3) NOT NULL, "
                f"ADD CONSTRAINT ck_{parent}_language CHECK (language IN ('ru','en','zh','all'))"
            )
        )


async def main(apply: bool, path: Path):
    url = os.environ.get("OW_TAG_MIGRATION_DATABASE_URL", "")
    if not url.startswith("mysql+aiomysql://"):
        raise SystemExit("Set OW_TAG_MIGRATION_DATABASE_URL to a mysql+aiomysql URL")
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            await migrate(conn, apply, path)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument(
        "--languages", type=Path, default=Path(__file__).with_name("tag_languages.tsv")
    )
    args = parser.parse_args()
    asyncio.run(main(args.apply, args.languages))
