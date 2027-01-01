"""Manager write contracts for immutable files and per-build requirements."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import Field, model_validator

from open_workshop_manager.api_models import ApiModel, BuildDetail, TagRead
from open_workshop_manager.limits import LIMITS
from open_workshop_manager.mods.filenames import ArchiveFilename
from open_workshop_manager.mods.relations import CONFLICT_KINDS, RelationKind

Id = Annotated[int, Field(gt=0, le=2147483647)]
Name = Annotated[
    str, Field(min_length=1, max_length=LIMITS.mod.name_max, pattern=r"\S")
]
Tags = Annotated[list[Id], Field(max_length=LIMITS.build.tags_max)]


class VersionRead(ApiModel):
    id: int
    mod_id: int
    name: str
    version_order: int | None
    status: Literal["draft", "published", "withdrawn"]
    published_at: datetime | None


class VersionDetail(VersionRead):
    builds: list[BuildDetail]


class VersionPagination(ApiModel):
    page_size: int
    has_next: bool
    next: int | None = Field(description="Pass this version ID as before_id.")


class VersionsPage(ApiModel):
    items: list[VersionDetail]
    pagination: VersionPagination


class BuildNode(ApiModel):
    tag_ids: Tags
    filename: str | None = None
    version_name: str | None = None
    size_direct: int | None = None
    mod_id: int
    build_id: int
    version_id: int
    selected: bool


class BuildEdge(ApiModel):
    build_id: int
    target_build_id: int
    relation_id: int


class BuildReport(ApiModel):
    status: Literal["ok", "invalid", "incomplete", "choice"]
    nodes: list[BuildNode] = Field(default_factory=list)
    tags: list[TagRead] = Field(default_factory=list)
    edges: list[BuildEdge] = Field(default_factory=list)
    build_ids: list[int] = Field(default_factory=list)
    warnings: list[dict]
    errors: list[dict]
    added: list[int] = Field(default_factory=list)
    choices: list[int] = Field(default_factory=list)
    code: str | None = None
    incomplete_search: bool = False


class VersionCreate(ApiModel):
    name: Name
    request_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")


class Rename(ApiModel):
    name: Name


class Publish(ApiModel):
    before_version_id: Id | None = None


class Rule(ApiModel):
    target_mod_id: Id
    kind: RelationKind
    target_build_id: Id | None = None
    lower_version_id: Id | None = None
    lower_inclusive: bool = False
    upper_version_id: Id | None = None
    upper_inclusive: bool = False
    target_build_tag_ids: Tags = Field(default_factory=list)
    any_of_group_id: Id | None = None
    target_load_order: Literal["before", "after"] | None = None
    order_strength: Literal["required", "recommended"] | None = None

    @model_validator(mode="after")
    def check_fields(self):
        if self.target_build_id and (
            self.lower_version_id or self.upper_version_id or self.target_build_tag_ids
        ):
            raise ValueError("An exact build excludes version and tag constraints.")
        if (self.lower_inclusive and not self.lower_version_id) or (
            self.upper_inclusive and not self.upper_version_id
        ):
            raise ValueError("Only a specified boundary can be inclusive.")
        if (
            self.lower_version_id
            and self.lower_version_id == self.upper_version_id
            and not (self.lower_inclusive and self.upper_inclusive)
        ):
            raise ValueError("Empty version range.")
        if self.any_of_group_id and self.kind != "required":
            raise ValueError("Only required dependencies may be alternatives.")
        if bool(self.target_load_order) != bool(self.order_strength):
            raise ValueError("Order direction and strength must be supplied together.")
        if self.kind in CONFLICT_KINDS and self.target_load_order:
            raise ValueError("A conflict cannot specify load order.")
        self.target_build_tag_ids = sorted(set(self.target_build_tag_ids))
        return self


class FileLookup(ApiModel):
    file_ref: str = Field(min_length=1, max_length=255)


class ResolvedFile(ApiModel):
    filename: str
    pack_format: str


class TagChanges(ApiModel):
    add: Tags = Field(default_factory=list)
    remove: Tags = Field(default_factory=list)

    @model_validator(mode="after")
    def distinct(self):
        ids = self.add + self.remove
        if not ids or len(ids) != len(set(ids)):
            raise ValueError("Provide distinct tag changes.")
        return self


class RuleUpdate(ApiModel):
    id: Id
    target_mod_id: Id | None = None
    kind: RelationKind | None = None
    target_build_id: Id | None = None
    lower_version_id: Id | None = None
    lower_inclusive: bool | None = None
    upper_version_id: Id | None = None
    upper_inclusive: bool | None = None
    target_build_tag_ids: TagChanges | None = None
    any_of_group_id: Id | None = None
    target_load_order: Literal["before", "after"] | None = None
    order_strength: Literal["required", "recommended"] | None = None

    @model_validator(mode="after")
    def check_fields(self):
        if not self.model_fields_set - {"id"}:
            raise ValueError("Provide changed rule fields.")
        for field in ("target_mod_id", "kind", "target_build_tag_ids", "lower_inclusive", "upper_inclusive"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null.")
        return self


class RuleChanges(ApiModel):
    add: list[Rule] = Field(default_factory=list, max_length=LIMITS.build.rule_changes_max)
    update: list[RuleUpdate] = Field(default_factory=list, max_length=LIMITS.build.rule_changes_max)
    remove: list[Id] = Field(default_factory=list, max_length=LIMITS.build.rule_changes_max)

    @model_validator(mode="after")
    def distinct(self):
        ids = [r.id for r in self.update] + self.remove
        if not 0 < len(ids) + len(self.add) <= LIMITS.build.rule_changes_max:
            raise ValueError(f"Supply 1 to {LIMITS.build.rule_changes_max} changes.")
        if len(ids) != len(set(ids)):
            raise ValueError("Each rule may be changed once.")
        return self


class BuildEdit(ApiModel):
    revision: int = Field(ge=0)
    filename: ArchiveFilename | None = None
    tag_ids: TagChanges | None = None
    relations: RuleChanges | None = None

    @model_validator(mode="after")
    def check_edit(self):
        if not self.model_fields_set - {"revision"} or any(
            getattr(self, k) is None for k in self.model_fields_set
        ):
            raise ValueError("Supply filename, tag_ids or relations.")
        return self


class BuildEdited(ApiModel):
    revision: int
    added_ids: list[int] = Field(description="Rule IDs in the order of relations.add.")


class CheckBuilds(ApiModel):
    game_id: Id
    build_ids: list[Id] = Field(max_length=LIMITS.build.members_max)
    # Pinned builds are never exchanged. The picker may choose for these mods.
    mod_ids: list[Id] = Field(default_factory=list, max_length=LIMITS.build.members_max)
    resolve: bool = False
    sort: bool = Field(
        default_factory=lambda data: data.get("resolve", False),
        description="Suggest a stable load order. Defaults to the value of resolve.",
    )

    @model_validator(mode="after")
    def check_selection(self):
        if len(self.build_ids) + len(self.mod_ids) > LIMITS.build.members_max:
            raise ValueError(f"Select up to {LIMITS.build.members_max} components.")
        if self.mod_ids and not self.resolve:
            raise ValueError("Choosing a build requires resolve=true.")
        if len(set(self.build_ids)) != len(self.build_ids) or len(
            set(self.mod_ids)
        ) != len(self.mod_ids):
            raise ValueError("Duplicate selection.")
        return self
