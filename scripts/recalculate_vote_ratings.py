#!/usr/bin/env python3
"""Preview or reconcile stored ratings with current votes.

Without --apply this only reports differences. Objects without current votes
are checked too: their expected rating and vote count are zero.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from sqlalchemy import and_, case, func, select

from open_workshop_manager import reputation
from open_workshop_manager.sql_logic import sql_account as account, sql_catalog as catalog


MODELS = {"mod": catalog.Mod, "modpack": catalog.Modpack, "profile": account.Account}


async def reconcile_one(sessions, kind: str, target_id: int, *, apply: bool):
    """Return old and recalculated values; commit a change only when requested."""
    model = MODELS[kind]
    async with sessions.begin() as session:
        # Match the voting path: take the target lock before any consistent
        # read, so a concurrent vote cannot invalidate the recalculation.
        row = await session.get(model, target_id, with_for_update=apply)
        if row is None:
            return None
        summary = await reputation.load_vote_summary(session, target_type=kind, target_id=target_id)
        old_count = row.votes_count if kind == "profile" else None
        before = (row.rating, old_count)
        after = (summary.rating, summary.votes_count if kind == "profile" else None)
        if apply and before != after:
            row.rating = summary.rating
            if kind == "profile":
                row.votes_count = summary.votes_count
        return before, after


async def candidate_ids(sessions, kind: str):
    """Page over objects and yield only those whose saved summary differs."""
    model = MODELS[kind]
    vote = account.ReputationVote
    last_id = 0
    while True:
        async with sessions() as session:
            fields = [model.id, model.rating, func.count(vote.id),
                      func.coalesce(func.sum(case((vote.value > 0, 1), else_=0)), 0)]
            group_fields = [model.id, model.rating]
            if kind == "profile":
                fields.append(model.votes_count)
                group_fields.append(model.votes_count)
            result = await session.execute(
                select(*fields)
                .outerjoin(vote, and_(vote.target_type == kind, vote.target_id == model.id))
                .where(model.id > last_id)
                .group_by(*group_fields)
                .order_by(model.id)
                .limit(1000)
            )
            page = result.all()
        if not page:
            return
        for item in page:
            target_id, rating, count, positive = item[:4]
            expected_rating = reputation._approval_percent(int(positive), int(count))
            if rating != expected_rating or (kind == "profile" and item[4] != count):
                yield int(target_id)
        last_id = int(page[-1][0])


async def run(args):
    sessions = account.AsyncSessionLocal
    total = changed = missing = 0
    kinds = [args.kind] if args.kind else list(MODELS)
    for kind in kinds:
        async def selected_ids():
            if args.id is not None:
                yield args.id
            else:
                async for target_id in candidate_ids(sessions, kind):
                    yield target_id

        async for target_id in selected_ids():
            result = await reconcile_one(sessions, kind, target_id, apply=args.apply)
            total += 1
            if result is None:
                missing += 1
                print(f"{kind} {target_id}: target not found", flush=True)
            elif result[0] != result[1]:
                changed += 1
                print(f"{kind} {target_id}: {result[0]} -> {result[1]}", flush=True)
    print(f"candidates={total} different={changed} missing={missing} mode={'apply' if args.apply else 'preview'}")
    await account.async_engine.dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kind", choices=tuple(MODELS))
    parser.add_argument("--id", type=int, help="check one target, including one with no votes")
    parser.add_argument("--apply", action="store_true", help="save recalculated values")
    args = parser.parse_args()
    if args.id is not None and (args.id <= 0 or args.kind is None):
        parser.error("--id requires --kind and a positive ID")
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
