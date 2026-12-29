"""Executable examples for constraints, branch selection and ordering."""

from collections import defaultdict
from time import monotonic
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from open_workshop_manager.mods.build_models import Rule
from open_workshop_manager.mods.solver import Budget, Exhausted, File, solve

A = File(101, 1, 1, 1, frozenset())
B = File(201, 2, 24, 2, frozenset({7, 9}))
ALT = File(202, 2, 24, 2, frozenset({6, 9}))
OLD = File(203, 2, 81, 1, frozenset({7, 9}))
C = File(301, 3, 7, 5, frozenset())
D = File(401, 4, 8, 7, frozenset())


def rule(source=A, target=B, kind="required", **extra):
    r = Rule(target_mod_id=target.mod_id, kind=kind, **extra)
    return SimpleNamespace(
        **r.model_dump(),
        build_id=source.id,
        tags=set(r.target_build_tag_ids),
        id=source.id * 10 + target.mod_id,
    )


def run(files, links, *, available=(), sort=False, budget=None):
    candidates = defaultdict(list)
    rules = defaultdict(list)
    for f in available:
        candidates[f.mod_id].append(f)
    for r in links:
        rules[r.build_id].append(r)
    return solve(
        files,
        [],
        candidates,
        rules,
        {24: 2, 81: 1},
        resolve=bool(available),
        sort=sort,
        budget=budget or Budget(monotonic() + 2, 10000, 1000),
    )


@pytest.mark.parametrize(
    "kwargs",
    [
        dict(kind="optional", any_of_group_id=2),
        dict(kind="conflict", order_strength="required", target_load_order="after"),
        dict(target_load_order="before"),
        dict(order_strength="recommended"),
        dict(kind="conflict", severity="unstable"),
        dict(kind="unstable", any_of_group_id=1),
        dict(kind="unstable", target_load_order="before", order_strength="required"),
        dict(target_build_id=2, lower_version_id=3),
        dict(target_build_id=2, target_build_tag_ids=[3]),
        dict(lower_inclusive=True),
        dict(lower_version_id=1, upper_version_id=1),
    ],
)
def test_invalid_rules(kwargs):
    with pytest.raises(ValidationError):
        rule(**kwargs)


def test_build_specific_repair_and_optional():
    r = rule(kind="optional", target_build_id=B.id)
    assert run([A], [r])["status"] == "ok"
    assert run([A, B], [r])["status"] == "ok"
    assert run([A, ALT], [r])["errors"][0]["code"] == "BUILD_MISMATCH"
    conflict = rule(kind="conflict", target_build_id=B.id)
    assert run([A, ALT], [conflict])["status"] == "ok"
    assert run([B, A], [conflict])["status"] == "invalid"


def test_hidden_alternative_cannot_replace_a_pinned_build():
    remaining = rule(any_of_group_id=3, target_build_id=B.id)
    report = run([A, ALT], [remaining], available=[B])
    assert report["status"] == "invalid"
    assert report["errors"][0]["code"] == "BUILD_MISMATCH"


def test_intersect_all_constraints_on_one_build():
    r = rule(target_build_tag_ids=[7], lower_version_id=81)
    assert run([A], [r], available=[OLD, ALT, B])["added"] == [B.id]
    assert (
        run([A, C], [r, rule(C, target_build_tag_ids=[6])], available=[B, ALT])[
            "status"
        ]
        == "invalid"
    )
    assert run([A], [rule(upper_version_id=24)], available=[B, OLD])["added"] == [
        OLD.id
    ]


@pytest.mark.parametrize("direction,first,second", [("before", B, A), ("after", A, B)])
def test_optional_strict_order(direction, first, second):
    r = rule(kind="optional", target_load_order=direction, order_strength="required")
    assert run([A], [r], available=[B])["added"] == []
    assert run([first, second], [r])["status"] == "ok"
    assert run([second, first], [r])["errors"][0]["code"] == "ORDER_REQUIRED"
    assert run([second, first], [r], sort=True)["build_ids"] == [first.id, second.id]
    r.order_strength = "recommended"
    result = run([second, first], [r])
    assert (
        result["status"] == "ok"
        and result["warnings"][0]["code"] == "ORDER_RECOMMENDED"
    )


def test_hard_and_soft_cycles():
    links = [
        rule(s, t, target_load_order="after", order_strength="required")
        for s, t in ((A, B), (B, C), (C, A))
    ]
    result = run([A, B, C], links, sort=True)
    assert result["errors"][0]["code"] == "ORDER_CYCLE"
    links[-1].order_strength = "recommended"
    result = run([C, A, B], links, sort=True)
    assert result["build_ids"] == [A.id, B.id, C.id] and len(result["warnings"]) == 1
    assert run([A, B], [rule(), rule(B, A)], sort=True)["status"] == "ok"


def test_backtrack_conflicting_transitive_dependency():
    links = [
        rule(any_of_group_id=1),
        rule(A, C, any_of_group_id=1),
        rule(B, D),
        rule(D, A, kind="conflict"),
    ]
    result = run([A], links, available=[B, C, D])
    assert result["status"] == "ok" and result["added"] == [C.id]
    assert len(result["edges"]) == 1
    assert run([A], links[:2], available=[B, C])["status"] == "choice"


def test_warnings_respect_pins_and_strongest_conflict():
    warn = rule(kind="unstable", target_build_id=B.id)
    assert run([A], [rule(), warn], available=[B, ALT])["added"] == [ALT.id]
    result = run([A, B], [warn], available=[ALT])
    assert result["status"] == "ok" and result["warnings"][0]["code"] == "UNSTABLE"
    result = run([A, B], [warn, rule(B, A, kind="conflict")])
    assert len(result["errors"]) == 1 and not result["warnings"]


def test_budget_does_not_report_incompatibility():
    with pytest.raises(Exhausted):
        run([A], [rule()], available=[B], budget=Budget(monotonic() + 1, 1, 100))


@pytest.mark.parametrize(
    "lo,hi,old,new",
    [
        (False, False, False, False),
        (True, False, True, False),
        (False, True, False, True),
        (True, True, True, True),
    ],
)
def test_open_and_closed_boundaries_follow_order_not_id(lo, hi, old, new):
    constraint = rule(
        lower_version_id=81, upper_version_id=24, lower_inclusive=lo, upper_inclusive=hi
    )
    assert (run([A, OLD], [constraint])["status"] == "ok") == old
    assert (run([A, B], [constraint])["status"] == "ok") == new


def test_exact_version_and_all_tags_on_a_single_file():
    exact = rule(
        lower_version_id=24,
        upper_version_id=24,
        lower_inclusive=True,
        upper_inclusive=True,
        target_build_tag_ids=[7, 9],
    )
    assert run([A], [exact], available=[ALT, OLD, B])["added"] == [B.id]
    assert (
        run([A], [exact], available=[ALT, OLD])["errors"][0]["code"]
        == "NO_MATCHING_TAGS"
    )
    assert (
        run([A], [exact], available=[OLD])["errors"][0]["code"] == "NO_MATCHING_VERSION"
    )
    assert (
        run([A], [rule(target_build_id=B.id)], available=[ALT])["errors"][0]["code"]
        == "NO_MATCHING_BUILD"
    )


def test_existing_alternative_does_not_add_a_second_loader():
    group = [rule(A, B, any_of_group_id=2), rule(A, C, any_of_group_id=2)]
    result = run([A, C], group, available=[B])
    assert result["added"] == []
    assert result["edges"][0]["target_build_id"] == C.id


def test_rejected_trial_never_replaces_selected_files():
    links = [rule(), rule(B, A, kind="conflict")]
    result = run([A], links, available=[B])
    assert result["status"] == "invalid" and result["build_ids"] == [A.id]
    assert not result["added"] and not result["edges"]


def test_installed_alternative_with_a_cycle_does_not_hide_valid_loader():
    links = [
        rule(
            A,
            B,
            any_of_group_id=1,
            target_load_order="before",
            order_strength="required",
        ),
        rule(A, C, any_of_group_id=1),
        rule(B, A, target_load_order="before", order_strength="required"),
    ]
    result = run([A, B], links, available=[C], sort=True)
    assert result["added"] == [C.id]
    assert result["status"] == "ok"


def test_unique_newest_chain_avoids_exponential_search():
    candidates = {}
    links = []
    for mid in range(1, 21):
        candidates[mid] = [
            File(100 * mid + i, mid, 100 * mid + i, i, frozenset())
            for i in range(5, 0, -1)
        ]
        if mid > 1:
            links.extend(rule(f, candidates[mid - 1][0]) for f in candidates[mid])
    result = run(
        [candidates[20][0]],
        links,
        available=[f for group in candidates.values() for f in group],
    )
    assert len(result["added"]) == 19 and not result.get("incomplete_search")
    assert all(i % 100 == 5 for i in result["added"])
