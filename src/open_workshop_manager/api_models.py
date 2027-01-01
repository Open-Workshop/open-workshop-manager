from __future__ import annotations

import datetime
from typing import Annotated, Any, Generic, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic.json_schema import SkipJsonSchema

from open_workshop_manager.limits import LIMITS
from open_workshop_manager.mods.filenames import ArchiveFilename
from open_workshop_manager.mods.relations import RelationKind


class ApiModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ReadModel(ApiModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)


class Pagination(ApiModel):
    page: int = Field(ge=0)
    page_size: int = Field(ge=1)
    offset: int = Field(ge=0)
    total: int = Field(ge=0)
    has_next: bool
    has_previous: bool


def stringify_source_id(value: object | None) -> str | None:
    if value is None:
        return None
    rendered = str(value).strip()
    return rendered or None


T = TypeVar("T")


class ListResponse(ApiModel, Generic[T]):
    items: list[T]
    pagination: Pagination


class GameRead(ReadModel):
    id: int
    condition: int = 0
    name: str
    short_description: str | None = None
    description: str | None = None
    type: str
    source: str
    source_id: str | None = Field(
        default=None,
        max_length=LIMITS.game.source_id_max,
        description="Opaque source-specific identifier for the game.",
    )
    mods_count: int | None = None
    mods_downloads: int | None = None
    created_at: datetime.datetime | None = None
    genres: list["GenreRead"] | None = None
    tags: list["TagRead"] | None = None
    resources: list["ResourceRead"] | None = None
    authors: dict[int, dict[str, bool]] | None = None

    @field_validator("source_id", mode="before")
    @classmethod
    def _normalize_source_id(cls, value: object | None) -> str | None:
        return stringify_source_id(value)


class GameCreate(ApiModel):
    name: str = Field(min_length=1, max_length=LIMITS.game.name_max)
    short_description: str | None = Field(
        default=None, max_length=LIMITS.game.short_desc_max
    )
    description: str | None = Field(default=None, max_length=LIMITS.game.desc_max)
    type: Literal["game", "app"] = "game"


class GamePatch(ApiModel):
    name: str | None = Field(
        default=None, min_length=1, max_length=LIMITS.game.name_max
    )
    short_description: str | None = Field(
        default=None, max_length=LIMITS.game.short_desc_max
    )
    description: str | None = Field(default=None, max_length=LIMITS.game.desc_max)
    type: Literal["game", "app"] | None = None
    source: str | None = Field(
        default=None, min_length=1, max_length=LIMITS.game.source_max
    )
    source_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=LIMITS.game.source_id_max,
        description="Opaque source-specific identifier for the game.",
    )

    @field_validator("source_id", mode="before")
    @classmethod
    def _normalize_source_id(cls, value: object | None) -> str | None:
        return stringify_source_id(value)


class GameListResponse(ListResponse[GameRead]):
    pass


TagLanguage = Literal["ru", "en", "zh"]
SourceLanguage = Literal["ru", "en", "zh", "all"]
TagText = Annotated[str, Field(min_length=1, max_length=LIMITS.tag.name_max)]


class TagNamesRead(ReadModel):
    translations: dict[TagLanguage, str] | None = None
    language: SourceLanguage | None = None
    original_name: str | None = None


class TagNamesWrite(ApiModel):
    translations: dict[TagLanguage, TagText | None] | None = Field(
        default=None, description="Only listed languages change. Set a value to null to restore the original."
    )
    language: SourceLanguage | None = Field(
        default=None, description="Source language. The explicit 'all' value reserves a common name in every language."
    )

    @field_validator("language")
    @classmethod
    def validate_language(cls, value):
        if value is None:
            raise ValueError("Language cannot be null")
        return value


class GenreRead(TagNamesRead):
    id: int
    name: str


class GenreCreate(TagNamesWrite):
    language: SourceLanguage
    name: str = Field(min_length=1, max_length=LIMITS.genre.name_max)


class GenrePatch(TagNamesWrite):
    name: str | None = Field(
        default=None, min_length=1, max_length=LIMITS.genre.name_max
    )


class GenreListResponse(ListResponse[GenreRead]):
    pass


class TagGroupRead(TagNamesRead):
    id: int
    name: str
    game_id: int


class TagGroupCreate(TagNamesWrite):
    language: SourceLanguage
    name: str = Field(min_length=1, max_length=LIMITS.tag.name_max)
    game_id: int = Field(ge=1)


class TagGroupPatch(TagNamesWrite):
    name: str | None = Field(default=None, min_length=1, max_length=LIMITS.tag.name_max)


class TagGroupListResponse(ListResponse[TagGroupRead]):
    pass


class TagRead(TagNamesRead):
    id: int
    name: str
    game_id: int
    unused: bool | None = None
    group: TagGroupRead | None = None


class TagCreate(TagNamesWrite):
    language: SourceLanguage
    name: str = Field(min_length=1, max_length=LIMITS.tag.name_max)
    game_id: int = Field(ge=1)
    group_id: int | None = Field(default=None, ge=1)


class TagPatch(TagNamesWrite):
    name: str | None = Field(default=None, min_length=1, max_length=LIMITS.tag.name_max)
    group_id: int | None = Field(default=None, ge=1)


class TagMerge(TagNamesWrite):
    language: SourceLanguage
    tags: list[int] = Field(
        min_length=2, description="Tag IDs to merge into a new tag."
    )
    group_id: int | None = Field(default=None, ge=1)
    title: str | None = Field(
        default=None, min_length=1, max_length=LIMITS.tag.name_max
    )


class TagListResponse(ListResponse[TagRead]):
    pass


class ResourceRead(ReadModel):
    id: int
    owner_type: str
    owner_id: int
    type: str
    sort_order: int
    url: str
    size: int | None = None
    created_at: datetime.datetime | None = None
    updated_at: datetime.datetime | None = None


class ResourceCreate(ApiModel):
    owner_type: Literal["mods", "games", "modpacks"]
    owner_id: int = Field(ge=1)
    type: str = Field(
        min_length=LIMITS.resource.type_min, max_length=LIMITS.resource.type_max
    )
    sort_order: int = Field(
        default=0,
        ge=LIMITS.resource.sort_order_min,
        le=LIMITS.resource.sort_order_max,
        description="Manual ordering key for resource lists.",
    )
    url: str = Field(
        min_length=LIMITS.resource.url_min, max_length=LIMITS.resource.url_max
    )


class ResourcePatch(ApiModel):
    type: str | None = Field(
        default=None,
        min_length=LIMITS.resource.type_min,
        max_length=LIMITS.resource.type_max,
    )
    url: str | None = Field(
        default=None,
        min_length=LIMITS.resource.url_min,
        max_length=LIMITS.resource.url_max,
    )
    sort_order: int | None = Field(
        default=None,
        ge=LIMITS.resource.sort_order_min,
        le=LIMITS.resource.sort_order_max,
        description="Manual ordering key for resource lists.",
    )


class ResourceListResponse(ListResponse[ResourceRead | str]):
    pass


class BuildRelationRead(ReadModel):
    target_filename: str | None = None
    lower_version_name: str | None = None
    upper_version_name: str | None = None
    id: int
    build_id: int
    target_mod_id: int
    kind: RelationKind
    target_build_id: int | None = None
    any_of_group_id: int | None = None
    lower_version_id: int | None = None
    upper_version_id: int | None = None
    lower_inclusive: bool
    upper_inclusive: bool
    target_load_order: Literal["before", "after"] | None = None
    order_strength: Literal["required", "recommended"] | None = None
    target_build_tag_ids: list[int]
    warning: Literal["PRIVATE_TARGET"] | None = None


class HiddenBuildTarget(ReadModel):
    warning: Literal["INACCESSIBLE_TARGET"]


class BuildRead(ReadModel):
    id: int
    version_id: int
    mod_id: int
    filename: str
    status: Literal["staging", "draft", "published", "withdrawn"]
    pack_format: str
    content_hash: str | None = None
    size_direct: int | None = None
    size_torrent: int | None = None
    size_unpacked: int | None = None
    published_at: datetime.datetime | None = None
    file_replaced_at: datetime.datetime | None = None


class RelationCounts(ReadModel):
    required: int
    optional: int
    conflicts: int
    requirements: int


class BuildDetail(BuildRead):
    relation_counts: RelationCounts | None = None
    edit_revision: int = 0
    tag_ids: list[int]
    relations: list[BuildRelationRead | HiddenBuildTarget]


class CardBuild(BuildDetail):
    version_name: str


class ModRead(ReadModel):
    id: int
    name: str
    short_description: str | None = None
    description: str | None = None
    source: str
    source_id: str | None = Field(
        default=None,
        max_length=LIMITS.mod.source_id_max,
        description="Opaque source-specific identifier for the mod.",
    )
    git_url: str | None = None
    game_id: int | None = None
    public: int
    adult: bool
    condition: str
    rating: int = Field(
        default=0,
        ge=0,
        le=100,
        description="Approval percentage rounded to a whole number.",
    )
    votes_count: int = Field(
        default=0,
        ge=0,
        description="Number of active votes used to calculate the approval percentage.",
    )
    current_vote: int | None = None
    downloads: int | None = None
    version_id: int | None = Field(
        default=None, description="Release of the selected card build."
    )
    build_id: int | None = Field(
        default=None, description="Published file used for card sizes and dates."
    )
    size_direct: int | None = None
    size_torrent: int | None = None
    size_unpacked: int | None = None
    created_at: datetime.datetime | None = None
    file_published_at: datetime.datetime | None = None
    file_replaced_at: datetime.datetime | None = None
    updated_at: datetime.datetime | None = None
    game: GameRead | None = None
    tags: list[TagRead] | None = None
    builds: list[CardBuild] | None = None
    authors: dict[int, dict[str, bool]] | None = None
    resources: list[ResourceRead] | None = None

    @field_validator("source_id", mode="before")
    @classmethod
    def _normalize_source_id(cls, value: object | None) -> str | None:
        return stringify_source_id(value)


class ModpackRead(ReadModel):
    id: int
    name: str
    short_description: str | None = None
    description: str | None = None
    source: str
    source_id: str | None = Field(
        default=None,
        max_length=LIMITS.mod.source_id_max,
        description="Opaque source-specific identifier for the modpack.",
    )
    game_id: int
    game: GameRead | None = None
    public: int
    adult: bool
    rating: int = Field(
        default=0,
        ge=0,
        le=100,
        description="Approval percentage rounded to a whole number.",
    )
    votes_count: int = Field(
        default=0,
        ge=0,
        description="Number of active votes used to calculate the approval percentage.",
    )
    current_vote: int | None = None
    downloads: int | None = None
    created_at: datetime.datetime | None = None
    updated_at: datetime.datetime | None = None
    authors: dict[int, dict[str, bool]] | None = None
    tags: list[TagRead] | None = None
    resources: list[ResourceRead] | None = None

    @field_validator("source_id", mode="before")
    @classmethod
    def _normalize_source_id(cls, value: object | None) -> str | None:
        return stringify_source_id(value)


class ModpackModRead(ReadModel):
    available: bool = Field(description="The pinned build is currently published.")
    filename: str | None = None
    version_name: str | None = None
    size_direct: int | None = None
    build_id: int
    mod_id: int
    sort_order: int = 0
    auto_added: bool = False


class ModpackModsRead(ReadModel):
    revision: int
    modpack_id: int
    items: list[ModpackModRead]
    install_separately: dict[int, str] = Field(
        default_factory=dict, description="Required mods without downloads, keyed by mod ID."
    )


class ModpackModUpsert(ApiModel):
    build_id: int = Field(ge=1, le=2147483647)
    mod_id: int = Field(ge=1, le=2147483647)
    auto_added: bool = False


class Composition(ApiModel):
    items: list[ModpackModUpsert] = Field(max_length=LIMITS.build.members_max)


MemberId = Annotated[int, Field(ge=1, le=2147483647)]
MemberPosition = Annotated[int, Field(ge=0, lt=LIMITS.build.members_max)]


class MemberAdd(ModpackModUpsert):
    sort_order: MemberPosition | None = None


class MemberUpdate(ApiModel):
    mod_id: MemberId
    build_id: MemberId | None = None
    auto_added: bool | None = None
    sort_order: MemberPosition | None = None

    @model_validator(mode="after")
    def check_fields(self):
        if not self.model_fields_set - {"mod_id"} or None in self.model_dump(exclude_unset=True).values():
            raise ValueError("Provide non-null member changes.")
        return self


class ModpackModsPatch(ApiModel):
    revision: int = Field(ge=0)
    add: list[MemberAdd] = Field(default_factory=list, max_length=LIMITS.build.members_max)
    update: list[MemberUpdate] = Field(default_factory=list, max_length=LIMITS.build.members_max)
    remove: list[MemberId] = Field(default_factory=list, max_length=LIMITS.build.members_max)

    @model_validator(mode="after")
    def check_changes(self):
        entries = [*self.add, *self.update]
        ids = [m.mod_id for m in entries] + self.remove
        positions = [m.sort_order for m in entries if m.sort_order is not None]
        if not ids or len(ids) != len(set(ids)) or len(entries) > LIMITS.build.members_max:
            raise ValueError("Supply one operation per mod.")
        if len(set(positions)) != len(positions):
            raise ValueError("Duplicate final position.")
        return self


class ModCreate(ApiModel):
    publish_stub: bool = False
    name: str = Field(min_length=1, max_length=LIMITS.mod.name_max)
    short_description: str | None = Field(
        default=None, max_length=LIMITS.mod.short_desc_max
    )
    description: str | None = Field(default=None, max_length=LIMITS.mod.desc_max)
    source: str = Field(default="local", min_length=1, max_length=LIMITS.mod.source_max)
    source_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=LIMITS.mod.source_id_max,
        description="Opaque source-specific identifier for the mod.",
    )
    git_url: str | None = Field(
        default=None, min_length=1, max_length=LIMITS.mod.git_url_max
    )
    game_id: int = Field(ge=1)
    public: int = Field(default=0, ge=0, le=2)
    adult: bool = False
    without_author: bool = False

    @field_validator("source_id", mode="before")
    @classmethod
    def _normalize_source_id(cls, value: object | None) -> str | None:
        return stringify_source_id(value)


class ModPatch(ApiModel):
    name: str | None = Field(default=None, min_length=1, max_length=LIMITS.mod.name_max)
    short_description: str | None = Field(
        default=None, max_length=LIMITS.mod.short_desc_max
    )
    description: str | None = Field(default=None, max_length=LIMITS.mod.desc_max)
    source: str | None = Field(
        default=None, min_length=1, max_length=LIMITS.mod.source_max
    )
    source_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=LIMITS.mod.source_id_max,
        description="Opaque source-specific identifier for the mod.",
    )
    git_url: str | None = Field(
        default=None, min_length=1, max_length=LIMITS.mod.git_url_max
    )
    game_id: int | None = Field(default=None, ge=1)
    public: int | None = Field(default=None, ge=0, le=2)
    adult: bool | None = None

    @field_validator("source_id", mode="before")
    @classmethod
    def _normalize_source_id(cls, value: object | None) -> str | None:
        return stringify_source_id(value)


class ModpackCreate(ApiModel):
    name: str = Field(min_length=1, max_length=LIMITS.mod.name_max)
    short_description: str | None = Field(
        default=None, max_length=LIMITS.mod.short_desc_max
    )
    description: str | None = Field(default=None, max_length=LIMITS.mod.desc_max)
    source: str = Field(default="local", min_length=1, max_length=LIMITS.mod.source_max)
    source_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=LIMITS.mod.source_id_max,
        description="Opaque source-specific identifier for the modpack.",
    )
    game_id: int = Field(ge=1)
    public: int = Field(default=0, ge=0, le=2)
    adult: bool = False
    without_author: bool = False

    @field_validator("source_id", mode="before")
    @classmethod
    def _normalize_source_id(cls, value: object | None) -> str | None:
        return stringify_source_id(value)


class ModpackPatch(ApiModel):
    name: str | None = Field(default=None, min_length=1, max_length=LIMITS.mod.name_max)
    short_description: str | None = Field(
        default=None, max_length=LIMITS.mod.short_desc_max
    )
    description: str | None = Field(default=None, max_length=LIMITS.mod.desc_max)
    source: str | None = Field(
        default=None, min_length=1, max_length=LIMITS.mod.source_max
    )
    source_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=LIMITS.mod.source_id_max,
        description="Opaque source-specific identifier for the modpack.",
    )
    game_id: Annotated[int, Field(ge=1)] | SkipJsonSchema[None] = None
    public: int | None = Field(default=None, ge=0, le=2)
    adult: bool | None = None

    @field_validator("source_id", mode="before")
    @classmethod
    def _normalize_source_id(cls, value: object | None) -> str | None:
        return stringify_source_id(value)


class ModpackListResponse(ListResponse[ModpackRead]):
    pass


class ModpackRatingRead(ReadModel):
    modpack_id: int
    rating: int = Field(
        ge=0,
        le=100,
        description="Approval percentage rounded to a whole number.",
    )
    votes_count: int = Field(
        ge=0,
        description="Number of active votes used to calculate the approval percentage.",
    )


class ModAuthorUpsert(ApiModel):
    owner: bool = False


PermissionCode = Annotated[str, Field(min_length=3, max_length=128, pattern=r"^[a-z][a-z0-9_]*(?::[a-z][a-z0-9_]*){1,2}$")]


class PermissionChanges(ApiModel):
    add: dict[PermissionCode, bool] = Field(default_factory=dict)
    update: dict[PermissionCode, bool] = Field(default_factory=dict)
    remove: list[PermissionCode] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_codes(self):
        codes = [*self.add,*self.update,*self.remove]
        if not codes or len(codes) != len(set(codes)):
            raise ValueError("Supply one operation per permission.")
        return self


class GameModeratorUpsert(ApiModel):
    rights_set_id: int | None = Field(default=None, gt=0)
    permissions_override: PermissionChanges | None = None


class GameModeratorRead(ReadModel):
    game_id: int
    user_id: int
    rights_set_id: int
    permissions_override: str | None = None


class ModListResponse(ListResponse[ModRead]):
    pass


class IntRangeRead(ReadModel):
    min: int | None = None
    max: int | None = None


class ModFeedRead(ReadModel):
    count: int
    size_direct: IntRangeRead
    size_torrent: IntRangeRead
    size_unpacked: IntRangeRead
    tag_groups: list[TagGroupRead] = Field(default_factory=list)


class IntListResponse(ListResponse[int]):
    pass


ModRead.model_rebuild()


class RatingVoteUpsert(ApiModel):
    value: Literal[-1, 0, 1] = Field(
        description="Vote value. `0` clears the current vote."
    )


class ModRatingRead(ReadModel):
    mod_id: int
    rating: int = Field(
        ge=0,
        le=100,
        description="Approval percentage rounded to a whole number.",
    )
    votes_count: int = Field(
        ge=0,
        description="Number of active votes used to calculate the approval percentage.",
    )


class ProfileRatingRead(ReadModel):
    profile_id: int
    rating: int = Field(
        ge=0,
        le=100,
        description="Approval percentage rounded to a whole number.",
    )
    votes_count: int = Field(
        ge=0,
        description="Number of active votes used to calculate the approval percentage.",
    )


class ProfileRatingState(ProfileRatingRead):
    current_vote: Literal[-1, 0, 1] | None = Field(
        default=None, description="The signed-in visitor's latest vote on this profile."
    )


class RatingHistoryRead(ReadModel):
    id: int
    target_type: Literal["mod", "modpack", "profile"]
    target_id: int
    target_name: str
    previous_value: int
    value: int
    reputation_delta: float
    mod_delta: int
    created_at: datetime.datetime | None = None


class RatingHistoryListResponse(ListResponse[RatingHistoryRead]):
    pass


class ModDownloadUrlRead(ApiModel):
    mod_id: int
    build_id: int
    download_url: str
    expires_at: datetime.datetime | None = None


class UploadRead(ReadModel):
    build_id: int | None = None
    id: str
    kind: str
    status: str
    transfer_url: str
    ws_url: str
    expires_at: datetime.datetime | None = None
    owner_type: str | None = None
    owner_id: int | None = None
    mode: str | None = None
    resource_id: int | None = None


class UploadWork(ReadModel):
    phase: Literal[
        "restoring", "checking", "unpacking", "checking_jar", "preparing", "storing",
        "retrying", "publishing", "waiting",
    ]
    attempt: int = Field(ge=0, description="Processing attempts started, zero while first queued.")
    elapsed_seconds: int = Field(ge=0, description="Time since acceptance, including queue and retries.")
    processed_bytes: int | None = Field(
        default=None, ge=0, description="Source bytes restored or checked, or decoded bytes when unpacking.",
    )
    files: int | None = Field(default=None, ge=0, description="Regular files fully decoded.")
    verified_bytes: int | None = Field(
        default=None, ge=0, description="New compressed bytes verified for this job alone.",
    )
    write_bytes: int | None = Field(
        default=None, gt=0, description="Total new compressed bytes for this archive after deduplication.",
    )

    @model_validator(mode="after")
    def consistent_write(self):
        if self.write_bytes is not None:
            if self.phase != "storing" or self.verified_bytes is None or self.verified_bytes > self.write_bytes:
                raise ValueError("Invalid archive write progress")
        if self.verified_bytes is not None and self.phase not in ("storing", "retrying"):
            raise ValueError("Verified bytes require a write or retry")
        return self


class UploadProgress(ReadModel):
    work: UploadWork | None = None
    state: Literal[
        "receiving", "paused", "queued", "processing", "finalizing", "interrupted", "expired",
        "recovering", "failed", "unavailable",
    ]
    bytes: int = Field(ge=0, description="Bytes confirmed by Storage, excluding incomplete parts.")
    total: int | None = Field(default=None, gt=0, description="Original file size in bytes, if known.")
    resume_seconds: int | None = Field(
        default=None, gt=0,
        description="Seconds remaining until the paused upload expires. Reading does not extend it.",
    )

    @model_validator(mode="after")
    def consistent_progress(self):
        if self.work:
            if self.state not in ("queued", "processing", "finalizing"):
                raise ValueError("Work requires an accepted upload")
            if self.work.phase in ("checking", "restoring") and self.work.processed_bytes is not None:
                if self.total is None or self.work.processed_bytes > self.total:
                    raise ValueError("Invalid source byte count")
        if self.total is not None and self.bytes > self.total:
            raise ValueError("Confirmed bytes exceed the file size")
        if self.state == "paused":
            if self.total is None or not self.bytes or self.resume_seconds is None:
                raise ValueError("Paused uploads require size, saved bytes and remaining time")
        elif self.resume_seconds is not None:
            raise ValueError("Only paused uploads have a resume deadline")
        return self


class BuildUploadRead(UploadProgress):
    id: str
    build_id: int
    mode: Literal["create", "replace"]
    filename: str


class BuildUploadListResponse(ListResponse[BuildUploadRead]):
    pass


class UploadStatusRead(ReadModel):
    status: str
    progress: UploadProgress | None = None
    expires_at: datetime.datetime | None = None


class UploadCreate(ApiModel):
    version_id: int | None = Field(default=None, ge=1, le=2147483647)
    build_id: int | None = Field(default=None, ge=1, le=2147483647)
    filename: ArchiveFilename | None = None
    request_id: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    kind: Literal["mod_archive", "resource_image", "profile_avatar"]
    owner_type: Literal["mod", "resource", "profile"]
    owner_id: int | None = Field(default=None, ge=1, le=2147483647)
    mode: Literal["create", "replace"]
    format: str | None = Field(default=None, min_length=1, max_length=16)
    resource_owner_type: Literal["mods", "games", "modpacks"] | None = None
    resource_owner_id: int | None = Field(default=None, ge=1, le=2147483647)
    resource_type: str | None = Field(
        default=None,
        min_length=LIMITS.resource.type_min,
        max_length=LIMITS.resource.type_max,
    )
    resource_sort_order: int | None = Field(
        default=None,
        ge=LIMITS.resource.sort_order_min,
        le=LIMITS.resource.sort_order_max,
        description="Sort order for `resource_image` uploads.",
    )


class ProfileRightsRead(ReadModel):
    admin: bool
    rights_set_id: int | None
    effective_rights_set_id: int
    permissions_override: str
    permissions: str


class ProfilePrivateRead(ReadModel):
    last_username_reset: datetime.datetime | None = None
    last_password_reset: datetime.datetime | None = None
    yandex: bool
    google: bool


class ProfileSearchRead(ReadModel):
    id: int
    username: str
    grade: str


class ProfileSearchListResponse(ListResponse[ProfileSearchRead]):
    pass


class ProfileGeneralRead(ReadModel):
    id: int
    username: str
    about: str
    avatar_url: str
    grade: str
    comments: int
    author_mods: int = Field(description="Published public mods by this user, including co-authored mods.")
    registration_date: datetime.datetime
    rating: int = Field(
        ge=0,
        le=100,
        description="Approval percentage across the profile's authored mods and modpacks.",
    )
    votes_count: int = Field(
        ge=0,
        description="Number of active votes across the profile's authored mods and modpacks.",
    )
    mute: bool
    mute_until: datetime.datetime | None = None


class ProfileRead(ApiModel):
    general: ProfileGeneralRead | None = None
    rating: ProfileRatingState | None = None
    rights: ProfileRightsRead | None = None
    private: ProfilePrivateRead | None = None


class ProfilePatch(ApiModel):
    username: str | None = Field(
        default=None,
        min_length=LIMITS.profile.username_min,
        max_length=LIMITS.profile.username_max,
    )
    about: str | None = Field(default=None, max_length=LIMITS.profile.about_max)
    grade: str | None = Field(
        default=None,
        min_length=LIMITS.profile.grade_min,
        max_length=LIMITS.profile.grade_max,
    )
    mute_until: datetime.datetime | None = None


class ProfilePasswordPatch(ApiModel):
    new_password: str = Field(
        min_length=LIMITS.profile.password_min,
        max_length=LIMITS.profile.password_max,
    )


class ProfileRightsPatch(ApiModel):
    admin: bool | None = None
    rights_set_id: int | None = Field(default=None, gt=0)
    permissions_override: PermissionChanges | None = None


class SessionCreate(ApiModel):
    method: Literal["password"] = "password"
    login: str = Field(min_length=1, max_length=LIMITS.session.login_max)
    password: str = Field(
        min_length=LIMITS.session.password_min,
        max_length=LIMITS.session.password_max,
    )


class SessionRead(ApiModel):
    user_id: int
    access_expires_at: datetime.datetime
    refresh_expires_at: datetime.datetime


class SessionRefreshRead(ApiModel):
    access_expires_at: datetime.datetime
    refresh_expires_at: datetime.datetime


class AssociationMapItem(ReadModel):
    id: int
    name: str


class BatchMapResponse(ApiModel):
    items_by_id: dict[str, list[Any]]
