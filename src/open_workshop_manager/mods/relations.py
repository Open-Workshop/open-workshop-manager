"""Shared vocabulary for catalog filters, build rules and the resolver."""

from typing import Literal, get_args

DependencyKind = Literal["required", "optional"]
ConflictKind = Literal["conflict", "unstable"]
RelationKind = Literal[DependencyKind, ConflictKind]
DEPENDENCY_KINDS = get_args(DependencyKind)
CONFLICT_KINDS = get_args(ConflictKind)
