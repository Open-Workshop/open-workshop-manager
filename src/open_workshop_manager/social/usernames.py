"""Allocate OAuth usernames under the database's uniqueness constraint."""

from __future__ import annotations

import secrets

from sqlalchemy.exc import IntegrityError

from open_workshop_manager.limits import LIMITS
from open_workshop_manager.sql_logic import sql_account as account


def is_username_conflict(error: IntegrityError) -> bool:
    original = str(error.orig).lower()
    return (
        "uq_accounts_username" in original
        or "unique constraint failed: accounts.username" in original
    )


async def create_provider_account(session, preferred_username: str, **fields):
    """Retry only username conflicts, leaving other database errors untouched."""
    for attempt in range(10):
        suffix = "" if attempt == 0 else "-" + secrets.token_hex(4)
        username = (
            preferred_username[: LIMITS.profile.username_max - len(suffix)] + suffix
        )
        try:
            async with session.begin_nested():
                row = account.Account(username=username, **fields)
                session.add(row)
                await session.flush()
            return row
        except IntegrityError as error:
            if not is_username_conflict(error) or attempt == 9:
                raise
    raise AssertionError("unreachable")
