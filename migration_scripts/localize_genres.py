"""Classify existing English genres once and add their Russian and Chinese names."""

from __future__ import annotations

import argparse
import asyncio
import os

from sqlalchemy import inspect, select, text
from sqlalchemy.ext.asyncio import create_async_engine

from open_workshop_manager.mods.tag_names import name_rows
from open_workshop_manager.sql_logic.sql_catalog import GenreTranslation

# Only exact source names in the reviewed legacy catalog are classified.
NAMES = {
    "sandbox": ("Песочница", "沙盒"),
    "RPG": ("Ролевая игра (RPG)", "角色扮演（RPG）"),
    "action": ("Экшен", "动作"),
    "adventure": ("Приключения", "冒险"),
    "automation": ("Автоматизация", "自动化"),
    "building": ("Строительство", "建造"),
    "colony simulation": ("Симулятор колонии", "殖民地模拟"),
    "horror": ("Хоррор", "恐怖"),
    "simulation": ("Симулятор", "模拟"),
    "strategy": ("Стратегия", "策略"),
    "survival": ("Выживание", "生存"),
}


async def migrate(conn, apply: bool):
    table = GenreTranslation.__table__
    columns = await conn.run_sync(lambda c: inspect(c).get_columns("genres"))
    language = next((c for c in columns if c["name"] == "language"), None)
    exists = await conn.run_sync(lambda c: inspect(c).has_table(table.name))
    source = "language" if language else "NULL"
    genres = list(
        await conn.execute(text(f"SELECT id, name, {source} FROM genres ORDER BY id"))
    )
    existing = {}
    seen = {}

    def check(row):
        normalized = row["normalized_text"]
        bucket = seen.setdefault(normalized, set())
        lang = row["language"]
        if lang in bucket or "all" in bucket or (lang == "all" and bucket):
            raise ValueError(f"Conflicting genre name: {normalized}")
        bucket.add(lang)

    if exists:
        for row in (await conn.execute(select(table))).mappings():
            check(row)
            existing[row["genre_id"], row["language"]] = row["text"]
    entries = []
    for ident, name, stored in genres:
        if stored:
            if existing.get((ident, stored)) != name:
                raise ValueError(f"Stale genre name index for #{ident}")
            continue  # Preserve all subsequent edits, including removed translations.
        if name not in NAMES:
            raise ValueError(f"Unclassified genre #{ident}: {name!r}")
        ru, zh = NAMES[name]
        for row in name_rows("en", name, {"ru": ru, "zh": zh}):
            check(row)
            entries.append(dict(genre_id=ident, **row))
    print(f"Genres: {len(genres)}, names to add: {len(entries)}")
    if not apply:
        return
    if not language:
        await conn.execute(
            text("ALTER TABLE genres ADD COLUMN language VARCHAR(3) NULL")
        )
    if not exists:
        await conn.run_sync(table.create)
    if entries:
        await conn.execute(table.insert(), entries)
        await conn.execute(
            text(
                "UPDATE genres g JOIN genre_translations t ON t.genre_id=g.id AND t.language='en' "
                "SET g.language='en' WHERE g.language IS NULL AND BINARY g.name=BINARY t.text"
            )
        )
    if not language or language["nullable"]:
        await conn.execute(
            text(
                "ALTER TABLE genres MODIFY language VARCHAR(3) NOT NULL, "
                "ADD CONSTRAINT ck_genres_language CHECK (language IN ('ru','en','zh','all'))"
            )
        )


async def main(apply: bool):
    url = os.environ.get("OW_TAG_MIGRATION_DATABASE_URL", "")
    if not url.startswith("mysql+aiomysql://"):
        raise SystemExit("Set OW_TAG_MIGRATION_DATABASE_URL to a mysql+aiomysql URL")
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            await migrate(conn, apply)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    asyncio.run(main(parser.parse_args().apply))
