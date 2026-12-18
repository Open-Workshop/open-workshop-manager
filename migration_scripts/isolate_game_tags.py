#!/usr/bin/env python3
"""Split shared tags and groups by game. Run with all catalog writers stopped.

OW_TAG_MIGRATION_DATABASE_URL must be an SQLAlchemy mysql+aiomysql URL.
Without --apply this script only checks and reports the existing data.
Take a verified database backup before using --apply; MySQL DDL commits implicitly.
"""

from __future__ import annotations

import argparse
import asyncio
import os

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

USAGE = """
SELECT tag_id, game_id FROM unity_allowed_mods_tags WHERE game_id IS NOT NULL
UNION SELECT mt.tag_id, m.game FROM unity_mods_tags mt JOIN mods m ON m.id=mt.mod_id WHERE m.game IS NOT NULL
UNION SELECT pt.tag_id, p.game FROM modpacks_tags pt JOIN modpacks p ON p.id=pt.modpack_id WHERE p.game IS NOT NULL
"""


async def run(apply: bool) -> None:
    url = os.environ.get("OW_TAG_MIGRATION_DATABASE_URL")
    if not url or not url.startswith("mysql+aiomysql://"):
        raise SystemExit("Set OW_TAG_MIGRATION_DATABASE_URL to a mysql+aiomysql URL")
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:

            async def scalar(sql: str) -> int:
                return int((await conn.scalar(text(sql))) or 0)

            existing_columns = await scalar(
                """SELECT COUNT(*) FROM information_schema.columns
                WHERE table_schema=DATABASE() AND table_name IN ('tags','tag_groups','unity_mods_tags','modpacks_tags') AND column_name='game_id'"""
            )
            if existing_columns:
                raise RuntimeError(
                    "game_id columns already exist: inspect migration state before proceeding"
                )
            expected_fks = {
                "tags": {"fk_tags_group_id"},
                "unity_mods_tags": {"unity_mods_tags_ibfk_1", "unity_mods_tags_ibfk_2"},
                "modpacks_tags": {
                    "fk_modpacks_tags_modpack_id",
                    "fk_modpacks_tags_tag_id",
                },
            }
            foreign_keys = (
                await conn.execute(text("""SELECT table_name, constraint_name
                FROM information_schema.table_constraints
                WHERE constraint_schema=DATABASE() AND constraint_type='FOREIGN KEY'
                AND table_name IN ('tags','unity_mods_tags','modpacks_tags')"""))
            ).all()
            found_fks = {(str(table), str(name)) for table, name in foreign_keys}
            missing_fks = [
                (table, name)
                for table, names in expected_fks.items()
                for name in names
                if (table, name) not in found_fks
            ]
            indexes = (
                (
                    await conn.execute(
                        text(
                            """SELECT DISTINCT index_name
                FROM information_schema.statistics WHERE table_schema=DATABASE()
                AND table_name='unity_mods_tags' AND index_name IN ('mod_id','tag_id')"""
                        )
                    )
                )
                .scalars()
                .all()
            )
            if missing_fks or set(indexes) != {"mod_id", "tag_id"}:
                raise RuntimeError(
                    "Unexpected legacy foreign keys or indexes; inspect schema before migration"
                )
            missing_game = await scalar(
                """SELECT
                (SELECT COUNT(*) FROM unity_allowed_mods_tags WHERE tag_id IS NULL OR game_id IS NULL) +
                (SELECT COUNT(*) FROM unity_mods_tags mt LEFT JOIN mods m ON m.id=mt.mod_id WHERE mt.mod_id IS NULL OR mt.tag_id IS NULL OR m.game IS NULL) +
                (SELECT COUNT(*) FROM modpacks_tags pt LEFT JOIN modpacks p ON p.id=pt.modpack_id WHERE pt.modpack_id IS NULL OR pt.tag_id IS NULL OR p.game IS NULL)"""
            )
            if missing_game:
                raise RuntimeError(
                    f"{missing_game} tag relationships lack a game; resolve them before migration"
                )
            duplicates = await scalar("""SELECT COUNT(*) FROM (
                SELECT mod_id, tag_id FROM unity_mods_tags GROUP BY mod_id, tag_id HAVING COUNT(*) > 1
            ) d""")
            if duplicates:
                raise RuntimeError(
                    f"{duplicates} duplicate mod-tag pairs must be resolved before migration"
                )
            usage_rows = (await conn.execute(text(USAGE))).all()
            games_by_tag: dict[int, set[int]] = {}
            for tag_id, game_id in usage_rows:
                games_by_tag.setdefault(int(tag_id), set()).add(int(game_id))
            tags = (
                await conn.execute(
                    text("SELECT id, name, group_id FROM tags ORDER BY id")
                )
            ).all()
            groups = (
                await conn.execute(text("SELECT id, name FROM tag_groups ORDER BY id"))
            ).all()
            if any(tag_id not in games_by_tag for tag_id, _, _ in tags):
                raise RuntimeError(
                    "Some tags have no identifiable game; resolve them before migration"
                )
            games_by_group: dict[int, set[int]] = {}
            for tag_id, _, group_id in tags:
                if group_id is not None:
                    games_by_group.setdefault(int(group_id), set()).update(
                        games_by_tag[int(tag_id)]
                    )
            if any(group_id not in games_by_group for group_id, _ in groups):
                raise RuntimeError(
                    "Some empty groups have no identifiable game; resolve them before migration"
                )
            print(
                f"Tags: {len(tags)}, game-specific tags: {sum(map(len, games_by_tag.values()))}; "
                f"groups: {len(groups)}, game-specific groups: {sum(map(len, games_by_group.values()))}"
            )
            if not apply:
                return

            await conn.commit()
            # DDL commits independently. If interrupted after this point, restore the backup.
            await conn.execute(
                text("ALTER TABLE tag_groups ADD COLUMN game_id INT NULL")
            )
            await conn.execute(text("ALTER TABLE tags ADD COLUMN game_id INT NULL"))
            await conn.execute(
                text("ALTER TABLE unity_mods_tags ADD COLUMN game_id INT NULL")
            )
            await conn.execute(
                text("ALTER TABLE modpacks_tags ADD COLUMN game_id INT NULL")
            )
            await conn.commit()
            await conn.execute(
                text(
                    "CREATE TEMPORARY TABLE ow_tag_map (old_id INT NOT NULL, game_id INT NOT NULL, new_id INT NOT NULL, PRIMARY KEY (old_id, game_id)) ENGINE=InnoDB"
                )
            )
            group_map: dict[tuple[int, int], int] = {}
            for group_id, name in groups:
                for pos, game_id in enumerate(sorted(games_by_group[int(group_id)])):
                    if pos == 0:
                        await conn.execute(
                            text("UPDATE tag_groups SET game_id=:game WHERE id=:id"),
                            {"game": game_id, "id": group_id},
                        )
                        new_id = int(group_id)
                    else:
                        result = await conn.execute(
                            text(
                                "INSERT INTO tag_groups (name,game_id) VALUES (:name,:game)"
                            ),
                            {"name": name, "game": game_id},
                        )
                        new_id = int(result.lastrowid)
                    group_map[(int(group_id), game_id)] = new_id
            for tag_id, name, group_id in tags:
                for pos, game_id in enumerate(sorted(games_by_tag[int(tag_id)])):
                    mapped_group = (
                        group_map[(int(group_id), game_id)]
                        if group_id is not None
                        else None
                    )
                    params = {
                        "name": name,
                        "game": game_id,
                        "group": mapped_group,
                        "id": tag_id,
                    }
                    if pos == 0:
                        await conn.execute(
                            text(
                                "UPDATE tags SET game_id=:game, group_id=:group WHERE id=:id"
                            ),
                            params,
                        )
                        new_id = int(tag_id)
                    else:
                        result = await conn.execute(
                            text(
                                "INSERT INTO tags (name,game_id,group_id) VALUES (:name,:game,:group)"
                            ),
                            params,
                        )
                        new_id = int(result.lastrowid)
                    await conn.execute(
                        text("INSERT INTO ow_tag_map VALUES (:old,:game,:new)"),
                        {"old": tag_id, "game": game_id, "new": new_id},
                    )
            for sql in (
                "UPDATE unity_mods_tags a JOIN mods m ON m.id=a.mod_id JOIN ow_tag_map x ON x.old_id=a.tag_id AND x.game_id=m.game SET a.tag_id=x.new_id, a.game_id=m.game",
                "UPDATE modpacks_tags a JOIN modpacks p ON p.id=a.modpack_id JOIN ow_tag_map x ON x.old_id=a.tag_id AND x.game_id=p.game SET a.tag_id=x.new_id, a.game_id=p.game",
            ):
                await conn.execute(text(sql))
            checks = (
                "SELECT COUNT(*) FROM tags t LEFT JOIN tag_groups g ON g.id=t.group_id WHERE t.game_id IS NULL OR (t.group_id IS NOT NULL AND t.game_id<>g.game_id)",
                "SELECT COUNT(*) FROM unity_mods_tags a JOIN mods m ON m.id=a.mod_id JOIN tags t ON t.id=a.tag_id WHERE NOT (a.game_id <=> m.game) OR NOT (a.game_id <=> t.game_id)",
                "SELECT COUNT(*) FROM modpacks_tags a JOIN modpacks p ON p.id=a.modpack_id JOIN tags t ON t.id=a.tag_id WHERE NOT (a.game_id <=> p.game) OR NOT (a.game_id <=> t.game_id)",
            )
            if any([await scalar(sql) for sql in checks]):
                raise RuntimeError("Post-migration consistency validation failed")
            await conn.commit()
            await conn.execute(
                text(
                    "ALTER TABLE tag_groups MODIFY game_id INT NOT NULL, ADD INDEX ix_tag_groups_game_id(game_id), ADD UNIQUE KEY uq_tag_groups_id_game(id,game_id), ADD CONSTRAINT fk_tag_groups_game FOREIGN KEY (game_id) REFERENCES games(id)"
                )
            )
            await conn.execute(
                text(
                    "ALTER TABLE tags MODIFY game_id INT NOT NULL, ADD INDEX ix_tags_game_id(game_id), ADD UNIQUE KEY uq_tags_id_game(id,game_id), ADD CONSTRAINT fk_tags_game FOREIGN KEY (game_id) REFERENCES games(id), DROP FOREIGN KEY fk_tags_group_id, ADD CONSTRAINT fk_tags_group_game FOREIGN KEY (group_id,game_id) REFERENCES tag_groups(id,game_id)"
                )
            )
            await conn.execute(
                text("ALTER TABLE mods ADD UNIQUE KEY uq_mods_id_game(id,game)")
            )
            await conn.execute(
                text("ALTER TABLE modpacks ADD UNIQUE KEY uq_modpacks_id_game(id,game)")
            )
            await conn.execute(
                text(
                    """ALTER TABLE unity_mods_tags
                DROP FOREIGN KEY unity_mods_tags_ibfk_1, DROP FOREIGN KEY unity_mods_tags_ibfk_2,
                DROP INDEX mod_id, DROP INDEX tag_id,
                MODIFY mod_id INT NOT NULL, MODIFY tag_id INT NOT NULL, MODIFY game_id INT NOT NULL,
                ADD UNIQUE KEY uq_mod_tags_mod_tag(mod_id,tag_id),
                ADD KEY ix_mod_tags_mod_game(mod_id,game_id), ADD KEY ix_mod_tags_tag_game(tag_id,game_id),
                ADD CONSTRAINT fk_mod_tags_mod_game FOREIGN KEY(mod_id,game_id) REFERENCES mods(id,game),
                ADD CONSTRAINT fk_mod_tags_tag_game FOREIGN KEY(tag_id,game_id) REFERENCES tags(id,game_id)"""
                )
            )
            await conn.execute(
                text(
                    """ALTER TABLE modpacks_tags
                DROP FOREIGN KEY fk_modpacks_tags_modpack_id, DROP FOREIGN KEY fk_modpacks_tags_tag_id,
                MODIFY game_id INT NOT NULL,
                ADD KEY ix_modpack_tags_pack_game(modpack_id,game_id), ADD KEY ix_modpack_tags_tag_game(tag_id,game_id),
                ADD CONSTRAINT fk_modpack_tags_pack_game FOREIGN KEY(modpack_id,game_id) REFERENCES modpacks(id,game) ON DELETE CASCADE,
                ADD CONSTRAINT fk_modpack_tags_tag_game FOREIGN KEY(tag_id,game_id) REFERENCES tags(id,game_id) ON DELETE CASCADE"""
                )
            )
            await conn.execute(text("DROP TABLE unity_allowed_mods_tags"))
            await conn.commit()
            print("Migration complete. Verify data before starting updated services.")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="modify the database; stop all writers first",
    )
    asyncio.run(run(parser.parse_args().apply))
