"""Named permissions stored as comma-separated code=0/1 rules."""

from __future__ import annotations

import re

from sqlalchemy import select

from open_workshop_manager.sql_logic import sql_account as account

_RULE = re.compile(r"([a-z][a-z0-9_]*(?::[a-z][a-z0-9_]*){1,2})=([01])\Z")


def parse_rules(value: str | None) -> dict[str, bool]:
    rules: dict[str, bool] = {}
    if not value:
        return rules
    for item in value.split(","):
        match = _RULE.fullmatch(item)
        if not match or len(match[1]) > 128 or match[1] in rules:
            raise ValueError("Invalid or duplicated permission rule")
        rules[match[1]] = match[2] == "1"
    return rules


def serialize_rules(rules: dict[str, bool]) -> str:
    return ",".join(f"{key}={int(value)}" for key, value in sorted(rules.items()))


async def validate_rules(session, value: str | None) -> str:
    rules = parse_rules(value)
    if rules:
        known = set(
            (
                await session.scalars(
                    select(account.PermissionDefinition.code).where(
                        account.PermissionDefinition.code.in_(rules)
                    )
                )
            ).all()
        )
        if rules.keys() - known:
            raise ValueError("Unknown permission code")
    return serialize_rules(rules)


async def apply_changes(session, current: str | None, changes) -> str:
    """Apply only the supplied permission codes while holding the owner row lock."""
    if changes is None:
        raise ValueError("Provide permission changes.")
    rules = parse_rules(current)
    if rules.keys() & changes.add.keys() or not rules.keys() >= set(changes.update) | set(changes.remove):
        raise ValueError("Permission selection has changed.")
    await validate_rules(session, serialize_rules(changes.add | changes.update))
    for code in changes.remove:
        del rules[code]
    return serialize_rules(rules | changes.add | changes.update)


async def validate_configured_sets(connection) -> None:
    rows = (
        await connection.execute(
            select(
                account.RightsSet.default_marker, account.RightsSet.permissions
            ).where(account.RightsSet.default_marker.in_(("default", "game_moderator")))
        )
    ).all()
    by_marker = {row.default_marker: row.permissions for row in rows}
    if set(by_marker) != {"default", "game_moderator"}:
        raise RuntimeError(
            "Both default and game_moderator rights sets must be configured"
        )
    codes = set(
        (await connection.execute(select(account.PermissionDefinition.code)))
        .scalars()
        .all()
    )
    for value in by_marker.values():
        if parse_rules(value).keys() - codes:
            raise RuntimeError("Configured rights set contains unknown permissions")


async def get_rights_set(session, row: account.Account) -> account.RightsSet:
    if row.rights_set_id is None:
        return await configured_rights_set(session, "default")
    else:
        role = await session.get(account.RightsSet, row.rights_set_id)
    if role is None:
        raise RuntimeError("The configured rights set is missing")
    return role


async def configured_rights_set(session, marker: str) -> account.RightsSet:
    result = await session.execute(
        select(account.RightsSet).where(account.RightsSet.default_marker == marker)
    )
    role = result.scalar_one_or_none()
    if role is None:
        raise RuntimeError(f"The configured {marker} rights set is missing")
    return role


async def effective_permissions(session, row: account.Account) -> str:
    role = await get_rights_set(session, row)
    return combine_permissions(role, row.permissions_override)


def combine_permissions(role: account.RightsSet, override: str | None) -> str:
    return combine_rules(role.permissions, override)


def combine_rules(base: str, override: str | None) -> str:
    rules = parse_rules(base)
    rules.update(parse_rules(override))
    return serialize_rules(rules)
