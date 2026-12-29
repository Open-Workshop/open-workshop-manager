"""Bounded resolution of build selections. Pure computation, no database calls."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter
from heapq import heappop, heappush
from itertools import product
from time import monotonic

from open_workshop_manager.limits import LIMITS
from open_workshop_manager.mods.relations import CONFLICT_KINDS


class Exhausted(Exception):
    pass


@dataclass
class Budget:
    deadline: float
    steps: int
    rows: int
    state_items: int = 150_000

    def spend(self, steps=1, rows=0, state_items=0):
        self.state_items -= state_items
        self.steps -= steps
        self.rows -= rows
        if (
            self.steps < 0
            or self.rows < 0
            or self.state_items < 0
            or monotonic() >= self.deadline
        ):
            raise Exhausted


@dataclass(frozen=True)
class File:
    id: int
    mod_id: int
    version_id: int
    order: int
    tags: frozenset[int]


def version_matches(rule, file, bounds):
    if file.mod_id != rule.target_mod_id:
        return False
    if rule.target_build_id:
        return rule.target_build_id == file.id
    lo, hi = rule.lower_version_id, rule.upper_version_id
    if lo and hi and lo == hi:
        return file.version_id == lo and rule.lower_inclusive and rule.upper_inclusive
    if lo and (
        file.order < bounds[lo]
        or (file.order == bounds[lo] and not rule.lower_inclusive)
    ):
        return False
    if hi and (
        file.order > bounds[hi]
        or (file.order == bounds[hi] and not rule.upper_inclusive)
    ):
        return False
    return True


def matches(rule, file, bounds):
    return version_matches(rule, file, bounds) and rule.tags <= file.tags


def issue(code, rule, target=None):
    value = {
        "code": code,
        "relation_id": rule.id,
        "build_id": rule.build_id,
        "target_mod_id": rule.target_mod_id,
    }
    if target:
        value["target_build_id"] = target.id
    return value


def load_order(ids, edges, sort, budget):
    """Stable topological order, with soft edges admitted only when acyclic."""
    rank = {key: i for i, key in enumerate(ids)}
    after = {key: set() for key in ids}
    strict, soft = [], []
    for r, f in edges:
        if not r.target_load_order:
            continue
        a, b = (
            (f.id, r.build_id)
            if r.target_load_order == "before"
            else (r.build_id, f.id)
        )
        if r.order_strength == "required":
            after[a].add(b)
            strict.append((a, b, r, f))
        else:
            soft.append((a, b, r, f))
    try:
        # TopologicalSorter takes predecessors.
        graph = TopologicalSorter()
        for a, b, r, f in strict:
            graph.add(b, a)
        graph.prepare()
    except CycleError as exc:
        return ids, [{"code": "ORDER_CYCLE", "build_ids": exc.args[1]}], []
    if sort:
        for a, b, _, _ in sorted(soft, key=lambda x: x[2].id):
            stack, seen = [b], set()
            while stack:
                node = stack.pop()
                if node in seen:
                    continue
                seen.add(node)
                budget.spend(1 + len(after[node]))
                if node == a:
                    break
                stack.extend(after[node])
            else:
                after[a].add(b)
        incoming = dict.fromkeys(ids, 0)
        for targets in after.values():
            for target in targets:
                incoming[target] += 1
        ready = []
        for key in ids:
            if not incoming[key]:
                heappush(ready, (rank[key], key))
        ids = []
        while ready:
            _, key = heappop(ready)
            ids.append(key)
            for target in after[key]:
                incoming[target] -= 1
                if not incoming[target]:
                    heappush(ready, (rank[target], target))
        rank = {key: i for i, key in enumerate(ids)}
    errors = [
        issue("ORDER_REQUIRED", r, f) for a, b, r, f in strict if rank[a] > rank[b]
    ]
    warnings = [
        issue("ORDER_RECOMMENDED", r, f) for a, b, r, f in soft if rank[a] > rank[b]
    ]
    return ids, errors, warnings


def unique_optimum(initial, requested, candidates, rules, budget):
    """Prove a lower bound on membership independent of any file choice.

    Only dependencies required by *every* possible build are unavoidable. If
    each of these mods has one newest file and that combination works without
    warnings, searching older versions cannot improve it or reveal a tie.
    """
    required = set(initial).union(requested)
    pending = list(required)
    while pending:
        mod = pending.pop()
        files = [initial[mod]] if mod in initial else candidates.get(mod, ())
        common = None
        for file in files:
            links = rules.get(file.id, ())
            budget.spend(1 + len(links))
            targets = {
                r.target_mod_id
                for r in links
                if r.kind == "required" and not r.any_of_group_id
            }
            common = targets if common is None else common & targets
            if not common:
                break
        for target in common or ():
            if target not in required:
                pending.append(target)
                required.add(target)
    optimum = dict(initial)
    for mod in required - initial.keys():
        files = candidates.get(mod, ())
        if not files:
            return None
        budget.spend(len(files))
        newest = max(files, key=lambda f: f.order)
        if sum(f.order == newest.order for f in files) > 1:
            return None
        optimum[mod] = newest
    return optimum


def solve(pinned, requested, candidates, rules, bounds, *, resolve, sort, budget):
    """Depth first search over remaining requirements, with a shared work budget."""
    best = None
    failure = None
    choices = set()
    seen = set()
    pinned_ids = [f.id for f in pinned]
    initial = {f.mod_id: f for f in pinned}

    optimum = (
        unique_optimum(initial, requested, candidates, rules, budget)
        if resolve
        else None
    )

    def evaluate(selected):
        budget.spend(1 + len(selected))
        errors, warnings, edges, alternatives = [], [], [], []
        conflicts = {}
        pending = []
        unused_alternatives = []
        for mod in requested:
            if mod not in selected:
                pending.append((None, mod))
        for source in selected.values():
            groups = defaultdict(list)
            for rule in rules.get(source.id, ()):
                budget.spend()
                target = selected.get(rule.target_mod_id)
                ok = target is not None and matches(rule, target, bounds)
                if rule.kind in CONFLICT_KINDS:
                    if ok:
                        pair = tuple(sorted((source.id, target.id)))
                        if pair not in conflicts or rule.kind == "conflict":
                            conflicts[pair] = rule
                elif rule.any_of_group_id:
                    groups[rule.any_of_group_id].append(rule)
                elif ok:
                    edges.append((rule, target))
                elif target:
                    errors.append(issue("BUILD_MISMATCH", rule, target))
                elif rule.kind == "required":
                    pending.append(([rule], None))
            for group in groups.values():
                matched = [
                    (r, selected[r.target_mod_id])
                    for r in group
                    if r.target_mod_id in selected
                    and matches(r, selected[r.target_mod_id], bounds)
                ]
                if matched:
                    alternatives.append(matched)
                    unused_alternatives.extend(
                        r for r in group if r.target_mod_id not in selected
                    )
                elif len(group) == 1 and group[0].target_mod_id in selected:
                    # Other alternatives may be hidden by access checks. A
                    # remaining requirement cannot replace an already chosen file.
                    rule = group[0]
                    errors.append(
                        issue("BUILD_MISMATCH", rule, selected[rule.target_mod_id])
                    )
                else:
                    pending.append((group, None))
        for rule in conflicts.values():
            if rule.kind == "conflict":
                errors.append(issue("CONFLICT", rule, selected[rule.target_mod_id]))
            else:
                warnings.append(issue("UNSTABLE", rule, selected[rule.target_mod_id]))
        next_options = None
        constraints = defaultdict(list)
        for group, _ in pending:
            if group and len(group) == 1:
                constraints[group[0].target_mod_id].append(group[0])
        for group, mod in pending:
            if not resolve:
                errors.append(
                    {
                        "code": "MISSING_DEPENDENCY",
                        "alternatives": [issue("REQUIRED", r) for r in group],
                    }
                )
                continue
            options = {}
            has_version = False
            if group and len(group) == 1:
                # A single target needs one file satisfying all its mandatory rules.
                key = group[0].target_mod_id
                requirements = constraints[key]
                if group[0] is not requirements[0]:
                    continue
                for file in candidates.get(key, ()):
                    budget.spend(len(requirements))
                    if all(version_matches(r, file, bounds) for r in requirements):
                        has_version = True
                        if all(r.tags <= file.tags for r in requirements):
                            options[file.id] = file
                if not options:
                    reason = (
                        "NO_MATCHING_TAGS" if has_version else "NO_MATCHING_VERSION"
                    )
                    if any(r.target_build_id for r in requirements) and not has_version:
                        reason = "NO_MATCHING_BUILD"
                    errors.append(
                        {
                            "code": reason,
                            "requirements": [
                                issue("REQUIRED", r) for r in requirements
                            ],
                        }
                    )
                elif next_options is None or len(options) < len(next_options):
                    next_options = list(options.values())
                continue
            for r in group or [None]:
                key = r.target_mod_id if r else mod
                if key in selected:
                    continue
                for file in candidates.get(key, ()):
                    budget.spend()
                    if not r or matches(r, file, bounds):
                        options[file.id] = file
            if not options:
                errors.append(
                    {
                        "code": "NO_MATCHING_BUILD",
                        "alternatives": [issue("REQUIRED", r) for r in group],
                    }
                    if group
                    else {"code": "NO_MATCHING_BUILD", "target_mod_id": mod}
                )
            elif next_options is None or len(options) < len(next_options):
                next_options = list(options.values())
        if not errors and next_options:
            return None, next_options
        ids = [f.id for f in selected.values()]
        # A group chooses one edge even if multiple alternatives are already installed.
        result = None
        score = None
        for combination in product(*alternatives):
            active = edges + list(combination)
            budget.spend(1 + len(ids) + len(active))
            ordered, problems, hints = load_order(ids, active, sort, budget)
            attempt = {
                "status": "invalid" if errors or problems else "ok",
                "build_ids": ordered,
                "errors": errors + problems,
                "warnings": warnings + hints,
                "edges": [
                    {
                        "relation_id": r.id,
                        "build_id": r.build_id,
                        "target_build_id": f.id,
                    }
                    for r, f in active
                ],
            }
            if result is None or (len(problems), len(hints)) < score:
                result, score = attempt, (len(problems), len(hints))
            if (not problems and not hints) or errors:
                break
        if resolve and not errors and result["errors"] and unused_alternatives:
            # An installed alternative may force an impossible load order.
            options = {}
            for r in unused_alternatives:
                for file in candidates.get(r.target_mod_id, ()):
                    budget.spend()
                    if matches(r, file, bounds):
                        options[file.id] = file
            if options:
                return None, list(options.values())
        return result, None

    def search():
        # One iterator per depth, never materialize the Cartesian product.
        nonlocal best, failure, choices
        selected = dict(initial)
        stack = []
        while True:
            if len(selected) > LIMITS.build.members_max:
                raise Exhausted
            key = tuple(sorted(f.id for f in selected.values()))
            if key not in seen:
                budget.spend(1 + len(key), state_items=len(key))
                seen.add(key)
                report, options = evaluate(selected)
                if options:
                    stack.append((len(selected), iter(options)))
                elif report["status"] == "ok":
                    score = (len(report["warnings"]), len(selected))
                    priority = {k: f.order for k, f in selected.items()}
                    if (
                        best is None
                        or score < best[0]
                        or (
                            score == best[0]
                            and priority.keys() == best[1].keys()
                            and all(priority[k] >= best[1][k] for k in priority)
                            and priority != best[1]
                        )
                    ):
                        best = (score, priority, report)
                        choices = set()
                        if not report["warnings"] and selected == optimum:
                            return
                    elif score == best[0] and (
                        priority.keys() != best[1].keys()
                        or any(priority[k] > best[1][k] for k in priority)
                        or priority == best[1]
                    ):
                        choices.update(
                            set(report["build_ids"]) ^ set(best[2]["build_ids"])
                        )
                elif failure is None:
                    failure = report
                    # Explain why a required candidate could not be used.
                    incoming = defaultdict(list)
                    for edge in report["edges"]:
                        incoming[edge["target_build_id"]].append(edge["relation_id"])
                    for error in report["errors"]:
                        if error["code"] == "CONFLICT":
                            left = incoming[error["build_id"]]
                            right = incoming[error["target_build_id"]]
                            # A single incoming requirement per side explains the conflict.
                            error["requirements"] = left[:1] + right[:1]
            while stack:
                base, remaining = stack[-1]
                while len(selected) > base:
                    selected.popitem()
                option = next(remaining, None)
                if option is not None:
                    selected[option.mod_id] = option
                    break
                stack.pop()
            else:
                return

    try:
        search()
    except Exhausted:
        if best is None:
            raise
        best[2]["incomplete_search"] = True
    if best is None:
        if resolve:
            failure.update(build_ids=pinned_ids, added=[], edges=[], warnings=[])
        return failure
    result = best[2]
    result["added"] = [i for i in result["build_ids"] if i not in pinned_ids]
    if choices:
        result.update(status="choice", choices=sorted(choices))
    return result
