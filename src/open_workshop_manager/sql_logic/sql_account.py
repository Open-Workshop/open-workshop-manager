from __future__ import annotations

import datetime
import hashlib
import secrets
from typing import TypedDict

from fastapi import Request
from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Table,
    insert,
    and_,
    func,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.dialects.mysql import DOUBLE
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from open_workshop_manager import access_client
from open_workshop_manager import settings as config
from open_workshop_manager import standarts

async_engine: AsyncEngine = create_async_engine(
    config.mysql_url("catalog"),
    pool_pre_ping=True,
)
engine = async_engine
AsyncSessionLocal = async_sessionmaker(async_engine, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


STANDART_STR_TIME = "%d.%m.%Y/%H:%M:%S"


class Account(Base):  # Аккаунты юзеров
    __tablename__ = "accounts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    yandex_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    google_id: Mapped[str | None] = mapped_column(String(512), nullable=True)

    # Deleted accounts retain their row, but no longer occupy a username.
    username: Mapped[str | None] = mapped_column(String(128), nullable=True)
    last_username_reset: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)

    about: Mapped[str] = mapped_column(String(512), default="")  # Ограничение 512 символов
    # если содержит "local" - обращаться к этому же серверу по id юзера, в ином случае содержит прямую ссылку, если пуст, то аватара нет
    avatar_url: Mapped[str] = mapped_column(
        String(512), default=""
    )  # если "local", так же содержит после себя .расширение_файла, т.е. "local.png", "local.webp"
    grade: Mapped[str] = mapped_column(String(128), default="")

    comments: Mapped[int] = mapped_column(Integer, default=0)
    author_mods: Mapped[int] = mapped_column(Integer, default=0)

    registration_date: Mapped[datetime.datetime] = mapped_column(DateTime)

    password_hash: Mapped[str | None] = mapped_column(String(512), nullable=True)
    last_password_reset: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)

    rating: Mapped[int] = mapped_column(Integer, default=0)
    votes_count: Mapped[int] = mapped_column(Integer, default=0)

    # Права пользователей
    admin: Mapped[bool] = mapped_column(
        Boolean, default=False
    )  # только админ может менять грейды у всех юзеров, а так же назначать новых админов и назначать права юзерам, дает доступ ко всем правам

    write_comments: Mapped[bool] = mapped_column(Boolean, default=True)  # писать и редактировать
    set_reactions: Mapped[bool] = mapped_column(Boolean, default=True)

    create_reactions: Mapped[bool] = mapped_column(Boolean, default=False)

    mute_until: Mapped[datetime.datetime | None] = mapped_column(
        DateTime, nullable=True
    )  # временное ограничение на все права социальными действиями на сервисе, активен если время тут больше текущего
    mute_users: Mapped[bool] = mapped_column(Boolean, default=False)  # право на мут пользователей

    publish_games: Mapped[bool] = mapped_column(Boolean, default=False)
    change_self_games: Mapped[bool] = mapped_column(Boolean, default=True)
    change_games: Mapped[bool] = mapped_column(Boolean, default=False)
    change_authorship_games: Mapped[bool] = mapped_column(Boolean, default=False)
    delete_games: Mapped[bool] = mapped_column(Boolean, default=False)

    publish_mods: Mapped[bool] = mapped_column(Boolean, default=True)
    change_authorship_mods: Mapped[bool] = mapped_column(Boolean, default=False)
    change_self_mods: Mapped[bool] = mapped_column(Boolean, default=True)
    change_mods: Mapped[bool] = mapped_column(Boolean, default=False)
    delete_self_mods: Mapped[bool] = mapped_column(Boolean, default=True)
    delete_mods: Mapped[bool] = mapped_column(Boolean, default=False)

    publish_modpacks: Mapped[bool] = mapped_column(Boolean, default=True)
    change_authorship_modpacks: Mapped[bool] = mapped_column(Boolean, default=False)
    change_self_modpacks: Mapped[bool] = mapped_column(Boolean, default=True)
    change_modpacks: Mapped[bool] = mapped_column(Boolean, default=False)
    delete_self_modpacks: Mapped[bool] = mapped_column(Boolean, default=True)
    delete_modpacks: Mapped[bool] = mapped_column(Boolean, default=False)

    create_forums: Mapped[bool] = mapped_column(Boolean, default=True)
    change_authorship_forums: Mapped[bool] = mapped_column(Boolean, default=False)
    change_self_forums: Mapped[bool] = mapped_column(Boolean, default=True)
    change_forums: Mapped[bool] = mapped_column(Boolean, default=False)
    delete_self_forums: Mapped[bool] = mapped_column(Boolean, default=True)
    delete_forums: Mapped[bool] = mapped_column(Boolean, default=False)

    change_username: Mapped[bool] = mapped_column(Boolean, default=True)
    change_about: Mapped[bool] = mapped_column(Boolean, default=True)
    change_avatar: Mapped[bool] = mapped_column(Boolean, default=True)

    vote_for_reputation: Mapped[bool] = mapped_column(Boolean, default=True)


Index("uq_accounts_username", Account.username, unique=True)


class ProfileDeletion(Base):
    """Durable cleanup for a hidden account whose avatar is being removed."""

    __tablename__ = "profile_deletions"

    account_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("accounts.id"), primary_key=True
    )
    avatar_path: Mapped[str | None] = mapped_column(String(512), nullable=True)
    cleanup_webp: Mapped[bool] = mapped_column(Boolean, nullable=False)
    retry_at: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)


Index("ix_profile_deletions_retry", ProfileDeletion.retry_at, ProfileDeletion.account_id)


blocked_account_creation = Table(
    "blocked_account_creation",
    Base.metadata,
    Column("yandex_id", Integer),
    Column("google_id", String(512)),
    Column("forget", DateTime),
)


class Session(Base):  # Теги для модов
    __tablename__ = "sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)

    owner_id: Mapped[int | None] = mapped_column(Integer, nullable=True)

    access_token: Mapped[str | None] = mapped_column(String(512), nullable=True)
    refresh_token: Mapped[str | None] = mapped_column(String(512), nullable=True)

    broken: Mapped[str | None] = mapped_column(
        String(124), nullable=True
    )  # Сессия закрыта по причине - `logout`, `too many sessions`

    login_method: Mapped[str | None] = mapped_column(String(124), nullable=True)

    last_request_date: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)
    start_date: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)
    end_date_access: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)
    end_date_refresh: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)


Index(
    "ix_sessions_access_refresh_broken",
    Session.access_token,
    Session.refresh_token,
    Session.broken,
    mysql_length={"access_token": 72, "refresh_token": 72, "broken": 16},
)
Index(
    "ix_sessions_refresh_broken",
    Session.refresh_token,
    Session.broken,
    mysql_length={"refresh_token": 72, "broken": 16},
)


black_list = Table(
    "black_list",
    Base.metadata,
    Column("user_id", Integer, ForeignKey("accounts.id")),
    Column("blocked_id", Integer, ForeignKey("accounts.id")),
    Column("when", DateTime),
)

game_and_author = Table(
    "games_and_authors",
    Base.metadata,
    Column("game_id", Integer, nullable=False),
    Column("user_id", Integer, ForeignKey("accounts.id"), nullable=False),
    Column("owner", Boolean, nullable=False),
)
Index("ix_games_and_authors_user_game", game_and_author.c.user_id, game_and_author.c.game_id)
Index("ix_games_and_authors_game_user", game_and_author.c.game_id, game_and_author.c.user_id, unique=True)

mod_and_author = Table(
    "mods_and_authors",
    Base.metadata,
    Column("user_id", Integer, ForeignKey("accounts.id")),
    Column(
        "owner", Boolean
    ),  # только овнеры могут удалять свои моды, передавать овнерство другим, приглашать других на правах члена (не может удалить мод и не может приглашать новых членов)
    Column("mod_id", Integer),
)

Index(
    "ix_mods_and_authors_user_mod",
    mod_and_author.c.user_id,
    mod_and_author.c.mod_id,
)
Index(
    "ix_mods_and_authors_mod_user",
    mod_and_author.c.mod_id,
    mod_and_author.c.user_id,
    unique=True,
)

modpack_and_author = Table(
    "modpacks_and_authors",
    Base.metadata,
    Column("user_id", Integer, ForeignKey("accounts.id")),
    Column("owner", Boolean),
    Column("modpack_id", Integer),
)

Index(
    "ix_modpacks_and_authors_user_modpack",
    modpack_and_author.c.user_id,
    modpack_and_author.c.modpack_id,
)
Index(
    "ix_modpacks_and_authors_modpack_user",
    modpack_and_author.c.modpack_id,
    modpack_and_author.c.user_id,
    unique=True,
)


class ReputationVote(Base):
    __tablename__ = "reputation_votes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    voter_id: Mapped[int] = mapped_column(Integer, ForeignKey("accounts.id"), nullable=False)
    target_type: Mapped[str] = mapped_column(String(16), nullable=False)
    target_id: Mapped[int] = mapped_column(Integer, nullable=False)
    value: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime, nullable=False, default=datetime.datetime.now)
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime,
        nullable=False,
        default=datetime.datetime.now,
        onupdate=datetime.datetime.now,
    )


Index(
    "ux_reputation_votes_voter_target",
    ReputationVote.voter_id,
    ReputationVote.target_type,
    ReputationVote.target_id,
    unique=True,
)


Index(
    "ix_reputation_votes_target_value",
    ReputationVote.target_type,
    ReputationVote.target_id,
    ReputationVote.value,
)


class ReputationVoteHistory(Base):
    __tablename__ = "reputation_vote_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    voter_id: Mapped[int] = mapped_column(Integer, ForeignKey("accounts.id"), nullable=False)
    target_type: Mapped[str] = mapped_column(String(16), nullable=False)
    target_id: Mapped[int] = mapped_column(Integer, nullable=False)
    target_name: Mapped[str] = mapped_column(String(128), nullable=False)
    previous_value: Mapped[int] = mapped_column(Integer, nullable=False)
    value: Mapped[int] = mapped_column(Integer, nullable=False)
    reputation_delta: Mapped[float] = mapped_column(DOUBLE, nullable=False)
    mod_delta: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime, nullable=False, default=datetime.datetime.now)


Index(
    "ix_reputation_vote_history_voter_created",
    ReputationVoteHistory.voter_id,
    ReputationVoteHistory.created_at,
)
Index(
    "ux_reputation_vote_history_voter_target",
    ReputationVoteHistory.voter_id,
    ReputationVoteHistory.target_type,
    ReputationVoteHistory.target_id,
    unique=True,
)


class Forum(Base):  # Форумы, личные сообщения и все что угодно
    __tablename__ = "forums"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)

    title: Mapped[str | None] = mapped_column(String(124), nullable=True)
    description: Mapped[str | None] = mapped_column(String(4096), nullable=True)  # Ограничение 4096 символов

    to_type: Mapped[str | None] = mapped_column(String(64), nullable=True)  # game / mod / private_messages
    to_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    author_id: Mapped[int | None] = mapped_column(Integer, nullable=True)

    reputation: Mapped[int | None] = mapped_column(Integer, nullable=True)

    creation_date: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)
    update_date: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)
    last_comment_date: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)


class Comment(Base):  # Теги для модов
    __tablename__ = "comments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)

    text: Mapped[str | None] = mapped_column(String(8192), nullable=True)

    forum_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reply_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    author_id: Mapped[int | None] = mapped_column(Integer, nullable=True)

    creation_date: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)
    update_date: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)

    reputation: Mapped[int | None] = mapped_column(Integer, nullable=True)


comments_reactions = Table(
    "unity_comments_reactions",
    Base.metadata,
    Column("comment_id", Integer, ForeignKey("comments.id")),
    Column("user_id", Integer, ForeignKey("accounts.id")),
    Column("reaction_id", Integer, ForeignKey("reactions.id")),
    Column("when", DateTime),
)


class Reaction(Base):  # Жанры для игр
    __tablename__ = "reactions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str | None] = mapped_column(String(124), nullable=True)
    icon_url: Mapped[str | None] = mapped_column(String(512), nullable=True)

    creation_date: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)
    update_date: Mapped[datetime.datetime | None] = mapped_column(DateTime, nullable=True)


class _SessionTokenEntry(TypedDict):
    token: str
    end: datetime.datetime


class SessionTokens(TypedDict):
    access: _SessionTokenEntry
    refresh: _SessionTokenEntry


SESSION_TOKEN_HASH_PREFIX = "sha256$"


def hash_session_token(token: str) -> str:
    return SESSION_TOKEN_HASH_PREFIX + hashlib.sha256(token.encode("utf-8")).hexdigest()


def generate_session_pair(
    now: datetime.datetime | None = None,
) -> tuple[str, str, datetime.datetime, datetime.datetime]:
    now = now or datetime.datetime.now()
    # Each URL-safe token contains 256 bits from the operating system CSPRNG.
    return (
        secrets.token_urlsafe(32),
        secrets.token_urlsafe(32),
        now + datetime.timedelta(minutes=40),
        now + datetime.timedelta(days=60),
    )


async def gen_session(
    user_id: int,
    session: AsyncSession,
    login_method: str = "unknown",
) -> SessionTokens:
    ddate = datetime.datetime.now()
    # Serialize login against the initial hiding of an account.
    owner = await session.get(Account, user_id, with_for_update=True)
    if owner is None or not owner.username:
        raise standarts.UnauthorizedError(detail="Account is unavailable.")
    result = await session.execute(
        select(Session).where(
            Session.owner_id == user_id,
            Session.broken.is_(None),
            Session.end_date_refresh > ddate,
        )
    )
    rows = result.scalars().all()

    if len(rows) > 9:
        await session.execute(
            update(Session)
            .where(Session.id.in_([row.id for row in rows]))
            .values(broken="too many sessions")
        )

    access_token, refresh_token, end_access, end_refresh = generate_session_pair(ddate)

    await session.execute(
        insert(Session).values(
            owner_id=user_id,
            access_token=hash_session_token(access_token),
            refresh_token=hash_session_token(refresh_token),
            login_method=login_method,
            last_request_date=ddate,
            start_date=ddate,
            end_date_access=end_access,
            end_date_refresh=end_refresh,
        )
    )

    return {
        "access": {"token": access_token, "end": end_access},
        "refresh": {"token": refresh_token, "end": end_refresh},
    }


async def no_from_russia(request: Request) -> str | None:
    if request.headers.get("CF-Connecting-IP", "") == "185.64.104.19":
        return "Запрещено на основании законодательства РФ."
    if request.headers.get("CF-IPCountry", "") == "RU":
        return "Запрещено на основании законодательства РФ."
    if request.headers.get("X-Region", "") == "ru":
        return "Запрещено на основании законодательства РФ."
    if request.headers.get("X-From-Russia", "") == "1":
        return "Запрещено на основании законодательства РФ."
    return None


def _access_context_from_rows(
    account_row: Account,
    session_row: Session,
) -> access_client.AccessState:
    password_change_available_at = (
        account_row.last_password_reset + datetime.timedelta(minutes=5)
        if account_row.last_password_reset
        else None
    )
    username_change_available_at = (
        account_row.last_username_reset + datetime.timedelta(days=30)
        if account_row.last_username_reset
        else None
    )
    return access_client.AccessState(
        authenticated=True,
        owner_id=account_row.id,
        login_method=session_row.login_method,
        admin=bool(account_row.admin),
        write_comments=bool(account_row.write_comments),
        set_reactions=bool(account_row.set_reactions),
        create_reactions=bool(account_row.create_reactions),
        mute_until=account_row.mute_until,
        mute_users=bool(account_row.mute_users),
        publish_games=bool(account_row.publish_games),
        change_self_games=bool(account_row.change_self_games),
        change_games=bool(account_row.change_games),
        change_authorship_games=bool(account_row.change_authorship_games),
        delete_games=bool(account_row.delete_games),
        publish_mods=bool(account_row.publish_mods),
        change_authorship_mods=bool(account_row.change_authorship_mods),
        change_self_mods=bool(account_row.change_self_mods),
        change_mods=bool(account_row.change_mods),
        delete_self_mods=bool(account_row.delete_self_mods),
        delete_mods=bool(account_row.delete_mods),
        publish_modpacks=bool(account_row.publish_modpacks),
        change_authorship_modpacks=bool(account_row.change_authorship_modpacks),
        change_self_modpacks=bool(account_row.change_self_modpacks),
        change_modpacks=bool(account_row.change_modpacks),
        delete_self_modpacks=bool(account_row.delete_self_modpacks),
        delete_modpacks=bool(account_row.delete_modpacks),
        create_forums=bool(account_row.create_forums),
        change_authorship_forums=bool(account_row.change_authorship_forums),
        change_self_forums=bool(account_row.change_self_forums),
        change_forums=bool(account_row.change_forums),
        delete_self_forums=bool(account_row.delete_self_forums),
        delete_forums=bool(account_row.delete_forums),
        change_username=bool(account_row.change_username),
        change_about=bool(account_row.change_about),
        change_avatar=bool(account_row.change_avatar),
        vote_for_reputation=bool(account_row.vote_for_reputation),
        last_username_reset=account_row.last_username_reset,
        last_password_reset=account_row.last_password_reset,
        password_change_available_at=password_change_available_at,
        username_change_available_at=username_change_available_at,
    )


def should_touch_session(
    last_request_date: datetime.datetime | None,
    now: datetime.datetime | None = None,
) -> bool:
    now = now or datetime.datetime.now()
    interval_raw = getattr(config, "SESSION_TOUCH_INTERVAL_SECONDS", 60)
    try:
        interval_seconds = int(interval_raw)
    except (TypeError, ValueError):
        interval_seconds = 60

    if interval_seconds <= 0 or last_request_date is None:
        return True

    try:
        return now - last_request_date >= datetime.timedelta(seconds=interval_seconds)
    except TypeError:
        return True


async def check_access(request: Request) -> access_client.AccessState | bool:
    access_token = request.cookies.get("accessToken", "")

    if not access_token:
        return False

    now = datetime.datetime.now()
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            select(Session).where(
                Session.access_token == hash_session_token(access_token),
                Session.broken.is_(None),
                Session.end_date_access > now,
                Session.end_date_refresh > now,
            )
        )
        session_row = result.scalar_one_or_none()
        if session_row is None or session_row.owner_id is None:
            return False

        account_row = await session.get(Account, session_row.owner_id)
        if account_row is None or not account_row.username:
            return False

        if should_touch_session(session_row.last_request_date, now):
            session_row.last_request_date = now
            await session.commit()
        return _access_context_from_rows(account_row, session_row)


async def update_session(request: Request) -> bool:
    access_result = await check_access(request=request)
    return bool(access_result and access_result.get("owner_id", -1) >= 0)


async def retire_legacy_session_tokens(connection) -> None:
    # Legacy values are bearer credentials. Retire them without changing
    # the reason on sessions that had already been closed.
    await connection.execute(
        update(Session)
        .where(
            or_(
                and_(
                    Session.access_token.is_not(None),
                    ~Session.access_token.startswith(SESSION_TOKEN_HASH_PREFIX),
                ),
                and_(
                    Session.refresh_token.is_not(None),
                    ~Session.refresh_token.startswith(SESSION_TOKEN_HASH_PREFIX),
                ),
            )
        )
        .values(
            access_token=None,
            refresh_token=None,
            broken=func.coalesce(Session.broken, "newformat"),
        )
    )


async def validate_username_schema(connection) -> None:
    if connection.dialect.name != "mysql":
        return
    nullable = (await connection.execute(text("""
        SELECT IS_NULLABLE FROM information_schema.columns
        WHERE table_schema = DATABASE() AND table_name = 'accounts'
          AND column_name = 'username'
    """))).scalar_one_or_none()
    index_ok = (await connection.execute(text("""
        SELECT COUNT(*) FROM (
            SELECT INDEX_NAME FROM information_schema.statistics
            WHERE table_schema = DATABASE() AND table_name = 'accounts'
              AND INDEX_NAME = 'uq_accounts_username' AND NON_UNIQUE = 0
            GROUP BY INDEX_NAME
            HAVING COUNT(*) = 1
               AND SUM(COLUMN_NAME = 'username' AND SUB_PART IS NULL) = 1
        ) valid_username_index
    """))).scalar_one()
    if nullable != "YES" or index_ok != 1:
        raise RuntimeError(
            "accounts.username schema is not ready; run "
            "scripts/ensure_unique_usernames.py and apply the required changes"
        )


async def init_models() -> None:
    async with async_engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
        await validate_username_schema(connection)
        await retire_legacy_session_tokens(connection)
