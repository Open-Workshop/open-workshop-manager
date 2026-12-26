"""Maintain accounts.author_mods under the mod row lock, in the mutation transaction."""

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from open_workshop_manager.sql_logic import sql_account as account


def is_listed(condition: int, visibility: int) -> bool:
    """Match the public /mods?author_id=… query, including co-authors."""
    return condition == 0 and visibility == 0


async def adjust_author_counts(
    session: AsyncSession,
    mod_id: int,
    delta: int,
    *,
    author_id: int | None = None,
) -> None:
    if not delta:
        return
    if author_id is None:
        authors = select(account.mod_and_author.c.user_id).where(
            account.mod_and_author.c.mod_id == mod_id
        )
        target = account.Account.id.in_(authors)
    else:
        target = account.Account.id == author_id

    # Atomic increments also serialize publications of *different* mods by the same author.
    await session.execute(
        update(account.Account)
        .where(target)
        .values(author_mods=func.coalesce(account.Account.author_mods, 0) + delta)
        .execution_options(synchronize_session=False)
    )
