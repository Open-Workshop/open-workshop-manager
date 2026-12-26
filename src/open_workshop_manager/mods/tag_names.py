"""Source names and translations for game-scoped tags and groups and global genres."""

from __future__ import annotations

import unicodedata
from contextvars import ContextVar
from typing import get_args

from fastapi import Header, Response

from sqlalchemy import and_, delete, or_, select
from sqlalchemy.orm.attributes import set_committed_value

from open_workshop_manager import standarts
from open_workshop_manager.api_models import TagLanguage, TagNamesWrite
from open_workshop_manager.sql_logic.sql_catalog import (
    Genre,
    GenreTranslation,
    Tag,
    TagGroup,
    TagTranslation,
)

LANGUAGES = get_args(TagLanguage)
requested_language: ContextVar[str | None] = ContextVar("tag_language", default=None)


async def tag_language(
    response: Response,
    x_tag_language: TagLanguage | None = Header(
        default=None,
        description="Display genres, tags and groups in this language if translated.",
    ),
):
    response.headers.add_vary_header("X-Tag-Language")
    token = requested_language.set(x_tag_language)
    try:
        yield
    finally:
        requested_language.reset(token)


NAME_CONFLICT = standarts.response_spec(
    standarts.build_problem(
        409,
        title="Conflict",
        code="TAG_NAME_CONFLICT",
        detail="This name is already in use for this game and language.",
    ),
    "Name conflict. The context identifies the existing tag or group.",
)


def normalize(text: str) -> str:
    return unicodedata.normalize("NFC", " ".join(text.split()).casefold())


def name_filter(model, query: str):
    labels = model.labels.property.mapper.class_
    return model.labels.any(
        labels.normalized_text.contains(normalize(query), autoescape=True)
    )


def translations(owner: Genre | Tag | TagGroup) -> dict[str, str]:
    return {
        row.language: row.text
        for row in getattr(owner, "labels", ())
        if row.language != owner.language
    }


def read_names(owner: Genre | Tag | TagGroup) -> dict:
    names = translations(owner)
    language = requested_language.get()
    fields = {"name": owner.name}
    if names:
        fields["translations"] = names
    if getattr(owner, "language", None):
        fields["language"] = owner.language
    if language and language in names:
        fields.update(original_name=owner.name, name=names[language])
    return fields


def name_rows(language: str, name: str, names: dict[str, str]) -> list[dict]:
    return [
        dict(language=lang, text=value, normalized_text=normalize(value))
        for lang, value in {language: name, **names}.items()
    ]


def _merge_names(sources: list[Tag], overrides: dict, primary: str) -> dict[str, str]:
    merged = {}
    for tag in sources:
        candidates = translations(tag)
        if tag.language != "all":
            candidates[tag.language] = tag.name
        for language, value in candidates.items():
            if language == primary or language in overrides:
                continue
            if language in merged and normalize(merged[language]) != normalize(value):
                raise standarts.ConflictError(
                    detail="Choose a translation for the merged tag.",
                    code="TAG_MERGE_TRANSLATION_CONFLICT",
                    context={"language": language},
                )
            merged.setdefault(language, value)
    return merged


async def save_names(
    session, owner: Genre | Tag | TagGroup, payload: TagNamesWrite, *, sources=None
):
    """Call under the game or genre catalog write lock in the owner transaction."""
    kind = "GENRE" if isinstance(owner, Genre) else "TAG"
    overrides = payload.translations or {}
    primary = payload.language or owner.language
    if primary == "all" and any(overrides.values()):
        raise standarts.BadRequestError(
            code=f"{kind}_SHARED_TRANSLATIONS",
            detail="Shared names cannot have translations.",
        )
    if primary in overrides:
        raise standarts.BadRequestError(
            code=f"{kind}_SOURCE_TRANSLATION",
            detail="Edit the original via name, not translations.",
        )
    if primary == "all":
        names = {}
    elif sources:
        names = _merge_names(sources, overrides, primary)
    else:
        names = translations(owner) if vars(owner).get("labels") else {}
        if primary in names and "name" not in payload.model_fields_set:
            raise standarts.ConflictError(
                detail="This language already has a translation.",
                code=f"{kind}_SOURCE_CONFLICT",
            )
        names.pop(primary, None)
        if (
            owner.language not in ("all", primary)
            and "name" in payload.model_fields_set
        ):
            old = next(
                (r.text for r in owner.labels if r.language == owner.language), None
            )
            if old and normalize(old) != normalize(owner.name):
                names[owner.language] = old
    for lang, value in overrides.items():
        if value is None:
            names.pop(lang, None)
        else:
            names[lang] = value.strip()
    owner.name = owner.name.strip()
    owner.language = primary
    rows = name_rows(primary, owner.name, names)
    if any(not row["normalized_text"] for row in rows):
        raise standarts.BadRequestError(
            code=f"{kind}_EMPTY_NAME", detail="A name cannot be blank."
        )

    if isinstance(owner, Genre):
        model = GenreTranslation
        column = model.genre_id
        scope = {}
    else:
        model = TagTranslation
        column = model.tag_id if isinstance(owner, Tag) else model.group_id
        scope = {"game_id": owner.game_id}
    replaced = [source.id for source in sources] if sources else [owner.id]
    # The lock also protects "all" against concurrent language-specific writes.
    match = await session.scalar(
        select(model)
        .filter_by(**scope)
        .where(
            or_(
                *(
                    and_(
                        model.normalized_text == row["normalized_text"],
                        (
                            True
                            if row["language"] == "all"
                            else model.language.in_((row["language"], "all"))
                        ),
                    )
                    for row in rows
                )
            ),
            column.is_(None) | column.not_in(replaced),
        )
        .limit(1)
    )
    if match:
        if isinstance(owner, Genre):
            detail = "This genre name is already in use for this language."
            context = {"genre_id": match.genre_id}
        else:
            detail = "This name is already in use for this game and language."
            context = {"tag_id": match.tag_id, "group_id": match.group_id}
        raise standarts.ConflictError(
            code=f"{kind}_NAME_CONFLICT",
            detail=detail,
            context={
                "language": match.language,
                "text": next(
                    r["text"]
                    for r in rows
                    if r["normalized_text"] == match.normalized_text
                ),
                **context,
            },
        )

    if sources or vars(owner).get("labels"):
        await session.execute(delete(model).where(column.in_(replaced)))
    labels = [model(**scope, **{column.key: owner.id}, **row) for row in rows]
    for row in labels:
        session.add(row)
    set_committed_value(owner, "labels", labels)
