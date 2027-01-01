from __future__ import annotations

import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Table,
    Text,
    UniqueConstraint,
    and_,
    inspect,
    text,
)
from sqlalchemy.dialects.mysql import DATETIME as MySQLDateTime
from sqlalchemy.dialects.mysql import LONGTEXT, VARCHAR
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, foreign, mapped_column, relationship

from open_workshop_manager import settings as config

async_engine: AsyncEngine = create_async_engine(
    config.mysql_url("catalog"),
    pool_pre_ping=True,
)
engine = async_engine
AsyncSessionLocal = async_sessionmaker(async_engine, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


class ModEventOutbox(Base):
    __tablename__ = "mod_event_outbox"

    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True
    )
    event_id: Mapped[str] = mapped_column(String(32), nullable=False, unique=True)
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    mod_id: Mapped[int] = mapped_column(Integer, nullable=False)
    payload: Mapped[str] = mapped_column(
        Text().with_variant(LONGTEXT, "mysql"), nullable=False
    )
    trace_context: Mapped[str] = mapped_column(Text, nullable=False)


# Связывающие БД
game_genres = Table(
    "unity_games_genres",
    Base.metadata,  # Теги для игр
    Column("game_id", Integer, ForeignKey("games.id")),
    Column("genre_id", Integer, ForeignKey("genres.id")),
)

mods_tags = Table(
    "unity_mods_tags",
    Base.metadata,
    Column("mod_id", Integer, nullable=False),
    Column("tag_id", Integer, nullable=False),
    Column("game_id", Integer, nullable=False),
    ForeignKeyConstraint(["mod_id", "game_id"], ["mods.id", "mods.game"], name="fk_mod_tags_mod_game"),
    ForeignKeyConstraint(["tag_id", "game_id"], ["tags.id", "tags.game_id"], name="fk_mod_tags_tag_game"),
    UniqueConstraint("mod_id", "tag_id", name="uq_mod_tags_mod_tag"),
)
Index("ix_mod_tags_mod_game", mods_tags.c.mod_id, mods_tags.c.game_id)
Index("ix_mod_tags_tag_game", mods_tags.c.tag_id, mods_tags.c.game_id)

modpacks_tags = Table(
    "modpacks_tags",
    Base.metadata,  # Теги для модпаков
    Column("modpack_id", Integer, nullable=False),
    Column("tag_id", Integer, nullable=False),
    Column("game_id", Integer, nullable=False),
    ForeignKeyConstraint(["modpack_id", "game_id"], ["modpacks.id", "modpacks.game"], name="fk_modpack_tags_pack_game", ondelete="CASCADE"),
    ForeignKeyConstraint(["tag_id", "game_id"], ["tags.id", "tags.game_id"], name="fk_modpack_tags_tag_game", ondelete="CASCADE"),
)
Index("ix_modpack_tags_pack_game", modpacks_tags.c.modpack_id, modpacks_tags.c.game_id)
Index("ix_modpack_tags_tag_game", modpacks_tags.c.tag_id, modpacks_tags.c.game_id)

Index(
    "ux_modpacks_tags_modpack_tag",
    modpacks_tags.c.modpack_id,
    modpacks_tags.c.tag_id,
    unique=True,
)
Index(
    "ix_modpacks_tags_tag_modpack",
    modpacks_tags.c.tag_id,
    modpacks_tags.c.modpack_id,
)


class ModVersion(Base):
    __tablename__ = "mod_versions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["mod_id", "game_id"],
            ["mods.id", "mods.game"],
            ondelete="CASCADE",
            onupdate="CASCADE",
        ),
        UniqueConstraint("mod_id", "version_order"),
        UniqueConstraint("mod_id", "id"),
        UniqueConstraint("id", "mod_id", "game_id"),
        UniqueConstraint("mod_id", "request_id"),
        CheckConstraint(
            "(status = 'draft' AND version_order IS NULL) OR "
            "(status IN ('published','withdrawn') AND version_order IS NOT NULL AND version_order > 0)"
        ),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    mod_id: Mapped[int]
    game_id: Mapped[int]
    name: Mapped[str] = mapped_column(String(128))
    request_id: Mapped[str] = mapped_column(String(64))
    version_order: Mapped[int | None]
    status: Mapped[str] = mapped_column(String(16), default="draft")
    published_at: Mapped[datetime.datetime | None]


class ModBuild(Base):
    __tablename__ = "mod_builds"
    __table_args__ = (
        ForeignKeyConstraint(
            ["version_id", "mod_id", "game_id"],
            ["mod_versions.id", "mod_versions.mod_id", "mod_versions.game_id"],
            ondelete="CASCADE",
            onupdate="CASCADE",
        ),
        UniqueConstraint("id", "mod_id"),
        UniqueConstraint("id", "game_id"),
        UniqueConstraint("id", "mod_id", "game_id"),
        UniqueConstraint("mod_id", "request_id"),
        Index("ix_build_card", "version_id", "status", "published_at", "id"),
        CheckConstraint("status IN ('staging','draft','published','withdrawn')"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    version_id: Mapped[int]
    mod_id: Mapped[int]
    game_id: Mapped[int]
    request_id: Mapped[str] = mapped_column(String(64))
    job_id: Mapped[str | None] = mapped_column(String(64), unique=True)
    file_ref: Mapped[str] = mapped_column(String(255), unique=True)
    filename: Mapped[str] = mapped_column(String(255))
    pack_format: Mapped[str] = mapped_column(String(16))
    content_hash: Mapped[str | None] = mapped_column(String(128))
    size_direct: Mapped[int | None] = mapped_column(BigInteger)
    size_torrent: Mapped[int | None] = mapped_column(BigInteger)
    size_unpacked: Mapped[int | None] = mapped_column(BigInteger)
    edit_revision: Mapped[int] = mapped_column(default=0, server_default=text("0"))
    file_replaced_at: Mapped[datetime.datetime | None]
    status: Mapped[str] = mapped_column(String(16), default="staging")
    published_at: Mapped[datetime.datetime | None]


build_tags = Table(
    "mod_build_tags",
    Base.metadata,
    Column("build_id", Integer, primary_key=True),
    Column("tag_id", Integer, primary_key=True),
    Column("game_id", Integer, nullable=False),
    ForeignKeyConstraint(
        ["build_id", "game_id"],
        ["mod_builds.id", "mod_builds.game_id"],
        ondelete="CASCADE",
    ),
    ForeignKeyConstraint(["tag_id", "game_id"], ["tags.id", "tags.game_id"]),
    Index("ix_build_tags_reverse", "tag_id", "build_id"),
)


# Derived under the mod lock, never supplied by a client.
search_builds = Table(
    "mod_search_builds",
    Base.metadata,
    Column("mod_id", Integer, primary_key=True),
    Column("priority", Integer, primary_key=True),
    Column("build_id", Integer, unique=True, nullable=False),
    Column("version_order", Integer, nullable=False),
    Column("size_direct", BigInteger),
    Column("size_unpacked", BigInteger),
    Column("size_torrent", BigInteger),
    ForeignKeyConstraint(
        ["build_id", "mod_id"],
        ["mod_builds.id", "mod_builds.mod_id"],
        ondelete="CASCADE",
    ),
)


class BuildRelation(Base):
    __tablename__ = "mod_build_relations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["build_id", "mod_id", "game_id"],
            ["mod_builds.id", "mod_builds.mod_id", "mod_builds.game_id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(["target_mod_id", "game_id"], ["mods.id", "mods.game"]),
        ForeignKeyConstraint(
            ["target_build_id", "target_mod_id"], ["mod_builds.id", "mod_builds.mod_id"]
        ),
        ForeignKeyConstraint(
            ["target_mod_id", "lower_version_id"],
            ["mod_versions.mod_id", "mod_versions.id"],
        ),
        ForeignKeyConstraint(
            ["target_mod_id", "upper_version_id"],
            ["mod_versions.mod_id", "mod_versions.id"],
        ),
        UniqueConstraint("id", "game_id"),
        CheckConstraint("mod_id <> target_mod_id"),
        CheckConstraint("kind IN ('required','optional','conflict','unstable')"),
        CheckConstraint(
            "any_of_group_id IS NULL OR (any_of_group_id > 0 AND kind='required')"
        ),
        CheckConstraint(
            "(target_load_order IS NULL AND order_strength IS NULL) OR "
            "(kind IN ('required','optional') AND target_load_order IS NOT NULL AND order_strength IS NOT NULL "
            "AND target_load_order IN ('before','after') AND order_strength IN ('required','recommended'))"
        ),
        CheckConstraint(
            "target_build_id IS NULL OR (lower_version_id IS NULL AND upper_version_id IS NULL)"
        ),
        CheckConstraint("lower_version_id IS NOT NULL OR NOT lower_inclusive"),
        CheckConstraint("upper_version_id IS NOT NULL OR NOT upper_inclusive"),
        CheckConstraint(
            "lower_version_id <> upper_version_id OR (lower_inclusive AND upper_inclusive)"
        ),
        Index("ix_build_rel_scope", "build_id", "target_mod_id", "kind"),
        Index("ix_build_rel_group", "build_id", "any_of_group_id"),
        Index("ix_build_rel_target", "target_mod_id", "kind", "mod_id"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    build_id: Mapped[int]
    mod_id: Mapped[int]
    game_id: Mapped[int]
    target_mod_id: Mapped[int]
    target_build_id: Mapped[int | None]
    kind: Mapped[str] = mapped_column(String(16))
    any_of_group_id: Mapped[int | None]
    lower_version_id: Mapped[int | None]
    upper_version_id: Mapped[int | None]
    lower_inclusive: Mapped[bool] = mapped_column(
        default=False, server_default=text("0")
    )
    upper_inclusive: Mapped[bool] = mapped_column(
        default=False, server_default=text("0")
    )
    target_load_order: Mapped[str | None] = mapped_column(String(16))
    order_strength: Mapped[str | None] = mapped_column(String(16))


relation_tags = Table(
    "mod_build_relation_tags",
    Base.metadata,
    Column("relation_id", Integer, primary_key=True),
    Column("tag_id", Integer, primary_key=True),
    Column("game_id", Integer, nullable=False),
    ForeignKeyConstraint(
        ["relation_id", "game_id"],
        ["mod_build_relations.id", "mod_build_relations.game_id"],
        ondelete="CASCADE",
    ),
    ForeignKeyConstraint(["tag_id", "game_id"], ["tags.id", "tags.game_id"]),
)


class ModFileDeletion(Base):
    """Storage work committed atomically with deletion of a mod."""

    __tablename__ = "mod_file_deletions"
    __table_args__ = (
        Index("ix_mod_file_deletions_due", "retry_at", "id"),
        CheckConstraint("kind IN ('archive', 'resource', 'jar')"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16))
    path: Mapped[str] = mapped_column(String(512))
    retry_at: Mapped[datetime.datetime]


class ModpackBuildDraft(Base):
    __tablename__ = "modpack_build_drafts"
    modpack_id: Mapped[int] = mapped_column(
        ForeignKey("modpacks.id", ondelete="CASCADE"), primary_key=True
    )
    items: Mapped[str] = mapped_column(Text().with_variant(LONGTEXT, "mysql"))


modpacks_and_mods = Table(
    "modpacks_and_mods",
    Base.metadata,
    Column(
        "modpack_id",
        Integer,
        ForeignKey("modpacks.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column(
        "mod_id", Integer, ForeignKey("mods.id", ondelete="CASCADE"), nullable=False
    ),
    Column("sort_order", Integer, nullable=False, server_default=text("0")),
    Column("build_id", Integer, nullable=False),
    ForeignKeyConstraint(
        ["build_id", "mod_id"], ["mod_builds.id", "mod_builds.mod_id"]
    ),
    Column("checked_revision", Integer),
    Column("auto_added", Boolean, nullable=False, server_default=text("0")),
)

Index(
    "ux_modpacks_and_mods_modpack_mod",
    modpacks_and_mods.c.modpack_id,
    modpacks_and_mods.c.mod_id,
    unique=True,
)
Index(
    "ix_modpacks_and_mods_modpack_sort",
    modpacks_and_mods.c.modpack_id,
    modpacks_and_mods.c.sort_order,
    modpacks_and_mods.c.mod_id,
)
Index(
    "ix_modpacks_and_mods_mod_modpack",
    modpacks_and_mods.c.mod_id,
    modpacks_and_mods.c.modpack_id,
)


# Основные БД
class Game(Base):  # Таблица "игры"
    __tablename__ = "games"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(128))
    type: Mapped[str] = mapped_column(String(32))

    short_description: Mapped[str | None] = mapped_column(String(512), nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)

    mods_downloads: Mapped[int] = mapped_column(BigInteger)
    mods_count: Mapped[int] = mapped_column(BigInteger)

    creation_date: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)

    source: Mapped[str] = mapped_column(String(64))
    source_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # 0: active, 1: resource cleanup is in progress.
    condition: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    deletion_retry_at: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)

    genres: Mapped[list["Genre"]] = relationship("Genre", secondary=game_genres, backref="games")


Index("ix_games_source_id", Game.source_id)
Index("ix_games_deletion_queue", Game.condition, Game.deletion_retry_at, Game.id)


class Mod(Base):  # Таблица "моды"
    __tablename__ = "mods"
    __table_args__ = (UniqueConstraint("id", "game", name="uq_mods_id_game"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(128))

    short_description: Mapped[str | None] = mapped_column(String(512), nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)

    rating: Mapped[int] = mapped_column(Integer, default=0, nullable=False, server_default=text("0"))

    condition: Mapped[int] = mapped_column(Integer)  # 0 - загружен, 1 - загружается
    public: Mapped[int] = mapped_column(
        Integer
    )  # 0 - публичен, 1 - публичен, не встречается в каталоге, не индексируется, 2 - доступен с предоставлением токена

    date_creation: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)
    date_edit: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)

    source: Mapped[str] = mapped_column(String(64))
    source_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    git_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    downloads: Mapped[int] = mapped_column(BigInteger)

    tags: Mapped[list["Tag"]] = relationship("Tag", secondary=mods_tags, backref="mods")
    game: Mapped[int | None] = mapped_column(Integer, ForeignKey("games.id"))
    adult: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


Index("ix_mods_source_id", Mod.source_id)
Index("ix_mods_game_downloads", Mod.condition, Mod.public, Mod.game, Mod.downloads)
Index(
    "ix_mods_name_search",
    Mod.condition,
    Mod.public,
    Mod.downloads,
    Mod.id,
    Mod.game,
    Mod.adult,
    Mod.name,
)
Index(
    "ix_mods_game_name_search",
    Mod.condition,
    Mod.public,
    Mod.game,
    Mod.downloads,
    Mod.id,
    Mod.adult,
    Mod.name,
)
Index("ix_mods_visible_created", Mod.condition, Mod.public, Mod.date_creation)


class Modpack(Base):  # Таблица "модпаки"
    __tablename__ = "modpacks"
    composition_revision: Mapped[int] = mapped_column(default=0, server_default=text("0"))
    __table_args__ = (UniqueConstraint("id", "game", name="uq_modpacks_id_game"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(128))

    short_description: Mapped[str | None] = mapped_column(String(512), nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)

    condition: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False, server_default=text("0")
    )
    public: Mapped[int] = mapped_column(Integer, default=0, nullable=False, server_default=text("0"))
    adult: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    rating: Mapped[int] = mapped_column(Integer, default=0, nullable=False, server_default=text("0"))
    downloads: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False, server_default=text("0"))

    date_creation: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)
    date_edit: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)

    source: Mapped[str] = mapped_column(String(64))
    source_id: Mapped[str | None] = mapped_column(String(255), nullable=True)

    game: Mapped[int] = mapped_column(Integer, ForeignKey("games.id"), nullable=False)
    mods: Mapped[list["Mod"]] = relationship(
        "Mod",
        secondary=modpacks_and_mods,
        backref="modpacks",
        viewonly=True,
    )
    tags: Mapped[list["Tag"]] = relationship("Tag", secondary=modpacks_tags, backref="modpacks")


Index("ix_modpacks_source_id", Modpack.source_id)


class Resource(Base):  # Ресурсы (скриншоты и лого)
    __tablename__ = "resources"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    type: Mapped[str] = mapped_column(String(64))
    sort_order: Mapped[int] = mapped_column(Integer, default=0)

    # Если начинается с local/, то по факту можно заменить на {config.STORAGE_URL}/(действие)/resource/...
    # При возвращении юзеру обязательно перерабатывать url в фактический (с точки зрения юзера)
    url: Mapped[str] = mapped_column(String(512))
    size: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    @property
    def real_url(self, action: str = "download") -> str:
        if self.url.startswith("local/"):
            return f"{config.STORAGE_URL}/{action}/resource/{self.url.replace('local/', '')}"
        return self.url

    date_event: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)

    owner_type: Mapped[str] = mapped_column(String(64))  # games, mods, etc...
    owner_id: Mapped[int] = mapped_column(Integer)


Index(
    "ix_resources_owner_type_owner_id_sort_order",
    Resource.owner_type,
    Resource.owner_id,
    Resource.sort_order,
    Resource.id,
)


class UploadJob(Base):  # Очередь загрузочных задач
    __tablename__ = "upload_jobs"
    __table_args__ = (
        UniqueConstraint("owner_type", "owner_id", "request_id", name="uq_archive_request"),
    )

    build_id: Mapped[int | None]
    request_id: Mapped[str | None] = mapped_column(String(64))
    filename: Mapped[str | None] = mapped_column(String(255))
    pack_format: Mapped[str | None] = mapped_column(String(16))
    previous_ref: Mapped[str | None] = mapped_column(String(255))

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    kind: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(32))
    transfer_url: Mapped[str] = mapped_column(String(2048))
    ws_url: Mapped[str] = mapped_column(String(2048))
    expires_at: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    owner_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    owner_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    mode: Mapped[str | None] = mapped_column(String(16), nullable=True)
    resource_id: Mapped[int | None] = mapped_column(Integer, nullable=True)


class ProviderAvatarImport(Base):
    """Durable source metadata; image bytes live only in Loader's queue."""
    __tablename__ = "provider_avatar_imports"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    job_id: Mapped[str] = mapped_column(String(64), ForeignKey("upload_jobs.id", ondelete="CASCADE"), unique=True)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False)
    source_url: Mapped[str] = mapped_column(String(2048), nullable=False)
    max_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    reset_pending: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime().with_variant(MySQLDateTime(fsp=6), "mysql"), nullable=False, default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None), index=True)
    next_attempt_at: Mapped[datetime.datetime] = mapped_column(DateTime().with_variant(MySQLDateTime(fsp=6), "mysql"), nullable=False, default=lambda: datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None), index=True)


class GenreTranslation(Base):
    """Genres are shared by all games, so the name index is global."""
    __tablename__ = "genre_translations"
    __table_args__ = (
        CheckConstraint("language IN ('ru','en','zh','all')", name="ck_genre_translation_language"),
        UniqueConstraint("genre_id", "language", name="uq_genre_translation_owner"),
        UniqueConstraint("language", "normalized_text", name="uq_genre_translation_name"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    genre_id: Mapped[int] = mapped_column(ForeignKey("genres.id", ondelete="CASCADE"))
    language: Mapped[str] = mapped_column(String(3))
    text: Mapped[str] = mapped_column(String(128))
    normalized_text: Mapped[str] = mapped_column(
        String(384).with_variant(VARCHAR(384, charset="utf8mb4", collation="utf8mb4_bin"), "mysql")
    )


class Genre(Base):
    __tablename__ = "genres"
    __table_args__ = (
        CheckConstraint("language IN ('ru','en','zh','all')", name="ck_genres_language"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(128))
    language: Mapped[str] = mapped_column(String(3), nullable=False)
    labels: Mapped[list[GenreTranslation]] = relationship(viewonly=True, lazy="selectin")


class TagTranslation(Base):
    """Index each actual name once, including the original."""
    __tablename__ = "tag_translations"
    __table_args__ = (
        ForeignKeyConstraint(["tag_id", "game_id"], ["tags.id", "tags.game_id"]),
        ForeignKeyConstraint(["group_id", "game_id"], ["tag_groups.id", "tag_groups.game_id"]),
        CheckConstraint("language IN ('ru','en','zh','all')", name="ck_translation_language"),
        CheckConstraint("(tag_id IS NULL) <> (group_id IS NULL)", name="ck_translation_owner"),
        UniqueConstraint("tag_id", "language", name="uq_translation_tag"),
        UniqueConstraint("group_id", "language", name="uq_translation_group"),
        UniqueConstraint("game_id", "language", "normalized_text", name="uq_translation_name"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tag_id: Mapped[int | None] = mapped_column(Integer)
    group_id: Mapped[int | None] = mapped_column(Integer)
    game_id: Mapped[int] = mapped_column(Integer)
    language: Mapped[str] = mapped_column(String(3))
    text: Mapped[str] = mapped_column(String(128))
    normalized_text: Mapped[str] = mapped_column(
        String(384).with_variant(VARCHAR(384, charset="utf8mb4", collation="utf8mb4_bin"), "mysql")
    )


class TagGroup(Base):
    __tablename__ = "tag_groups"
    __table_args__ = (
        UniqueConstraint("id", "game_id", name="uq_tag_groups_id_game"),
        CheckConstraint("language IN ('ru','en','zh','all')", name="ck_tag_groups_language"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    game_id: Mapped[int] = mapped_column(Integer, ForeignKey("games.id"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(128))
    language: Mapped[str] = mapped_column(String(3), nullable=False)
    labels: Mapped[list[TagTranslation]] = relationship(viewonly=True, lazy="selectin")


class Tag(Base):  # Теги для модов
    __tablename__ = "tags"
    __table_args__ = (
        UniqueConstraint("id", "game_id", name="uq_tags_id_game"),
        CheckConstraint("language IN ('ru','en','zh','all')", name="ck_tags_language"),
        ForeignKeyConstraint(
            ["group_id", "game_id"], ["tag_groups.id", "tag_groups.game_id"],
            name="fk_tags_group_game",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    game_id: Mapped[int] = mapped_column(Integer, ForeignKey("games.id"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(128))
    language: Mapped[str] = mapped_column(String(3), nullable=False)
    labels: Mapped[list[TagTranslation]] = relationship(viewonly=True, lazy="selectin")
    group_id: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )
    group: Mapped[TagGroup | None] = relationship(
        "TagGroup",
        primaryjoin=lambda: and_(
            foreign(Tag.group_id) == TagGroup.id,
            Tag.game_id == TagGroup.game_id,
        ),
        foreign_keys=lambda: [Tag.group_id],
        backref="tags",
    )


Index("ix_tags_group_id_name_id", Tag.group_id, Tag.name, Tag.id)


def _initialize_catalog(connection):
    schema = inspect(connection)
    tables = set(schema.get_table_names())

    def columns(table):
        return {c["name"] for c in schema.get_columns(table)} if table in tables else set()

    if "mod_builds" in tables and (
        "mod_search_builds_next" in tables
        or not set(search_builds.c.keys()) <= columns(search_builds.name)
    ):
        raise RuntimeError(
            "Run and verify the offline catalog_search migration before starting Manager."
        )

    if (
        "unity_mods_dependencies" in tables
        or "unity_mods_conflicts" in tables
        or "mod_versions_migration_pending" in tables
        or "pack_builds_next" in tables
        or "modpacks_and_mods_backup" in tables
        or ("modpacks_and_mods" in tables and "build_id" not in columns("modpacks_and_mods"))
        or {"size_direct", "size_torrent", "size_unpacked", "date_update_file"} & columns("mods")
        or "severity" in columns("mod_build_relations")
        or "replacement_migration_pending" in tables
        or ("mod_builds" in tables and (
            "edit_revision" not in columns("mod_builds")
            or "checked_revision" not in columns("modpacks_and_mods")
            or "composition_revision" not in columns("modpacks")
            or "file_replaced_at" not in columns("mod_builds")
            or "supersedes_id" in columns("mod_builds")
        ))
        or ("upload_jobs" in tables and not {
            "build_id", "request_id", "filename", "pack_format", "previous_ref"
        } <= columns("upload_jobs"))
    ):
        raise RuntimeError(
            "Run and verify the offline mod_versions migration before starting Manager."
        )
    Base.metadata.create_all(connection)


async def init_models() -> None:
    async with async_engine.begin() as connection:
        await connection.run_sync(_initialize_catalog)
