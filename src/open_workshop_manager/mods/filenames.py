"""Names accepted for archive uploads and build edits."""

from typing import Annotated

from pydantic import AfterValidator, Field

ARCHIVE_FORMATS = frozenset(
    {"jar", "zip", "7z", "rar", "tar", "tar.gz", "tar.xz", "tar.zst"}
)
_SUFFIXES = {f".{fmt}": fmt for fmt in ARCHIVE_FORMATS}
_SUFFIXES.update({".tgz": "tar.gz", ".txz": "tar.xz", ".tzst": "tar.zst"})


def archive_suffix(filename: str) -> str:
    name = filename.lower()
    return next((suffix for suffix in _SUFFIXES if name.endswith(suffix)), "")


def archive_format(filename: str) -> str | None:
    return _SUFFIXES.get(archive_suffix(filename))


def _validate(filename: str) -> str:
    suffix = archive_suffix(filename)
    stem = filename[: -len(suffix)]
    if (
        not suffix
        or not stem
        or stem != stem.strip()
        or stem.startswith(".")
        or stem.endswith(".")
    ):
        raise ValueError("Supply a file name with a supported archive extension.")
    return filename


ArchiveFilename = Annotated[
    str,
    Field(
        min_length=1,
        max_length=255,
        pattern=r'^[^/\\<>:"|?*\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]+$',
    ),
    AfterValidator(_validate),
]
