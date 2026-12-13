from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from ..config import MEDIA_TYPE_MAP, settings
from ..rclone_client import normalize_title_key

_RES_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?<![a-z0-9])2160p(?![a-z0-9])", re.IGNORECASE), "2160p"),
    (re.compile(r"(?<![a-z0-9])4k(?![a-z0-9])", re.IGNORECASE), "4K"),
    (re.compile(r"(?<![a-z0-9])1080p(?![a-z0-9])", re.IGNORECASE), "1080p"),
    (re.compile(r"(?<![a-z0-9])720p(?![a-z0-9])", re.IGNORECASE), "720p"),
    (re.compile(r"(?<![a-z0-9])480p(?![a-z0-9])", re.IGNORECASE), "480p"),
)
_SOURCE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?<![a-z0-9])remux(?![a-z0-9])", re.IGNORECASE), "REMUX"),
    (re.compile(r"(?<![a-z0-9])blu-?ray(?![a-z0-9])", re.IGNORECASE), "BluRay"),
    (re.compile(r"(?<![a-z0-9])web[-.]?dl(?![a-z0-9])", re.IGNORECASE), "WEB-DL"),
    (re.compile(r"(?<![a-z0-9])webrip(?![a-z0-9])", re.IGNORECASE), "WEBRip"),
)
_CODEC_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?<![a-z0-9])hevc(?![a-z0-9])", re.IGNORECASE), "HEVC"),
    (re.compile(r"(?<![a-z0-9])x265(?![a-z0-9])", re.IGNORECASE), "x265"),
    (re.compile(r"(?<![a-z0-9])h\.?265(?![a-z0-9])", re.IGNORECASE), "HEVC"),
)


def _match_first_token(text: str, patterns: tuple[tuple[re.Pattern[str], str], ...]) -> str | None:
    for pat, label in patterns:
        if pat.search(text):
            return label
    return None


def extract_quality_tag(folder_name: str, video_filenames: list[str] | None = None) -> str | None:
    """Extract a concise resolution/source/codec tag (e.g. '1080p · HEVC') from folder/video names."""
    res = _match_first_token(folder_name, _RES_PATTERNS)
    src = _match_first_token(folder_name, _SOURCE_PATTERNS)
    codec = _match_first_token(folder_name, _CODEC_PATTERNS)

    if video_filenames and (res is None or src is None or codec is None):
        joined = " ".join(video_filenames)
        if res is None:
            res = _match_first_token(joined, _RES_PATTERNS)
        if src is None:
            src = _match_first_token(joined, _SOURCE_PATTERNS)
        if codec is None:
            codec = _match_first_token(joined, _CODEC_PATTERNS)

    parts = [p for p in (res, src, codec) if p]
    return " · ".join(parts) if parts else None


def titles_fuzzy_match(a: dict[str, Any], b: dict[str, Any]) -> bool:
    if a["norm_key"] and b["norm_key"] == a["norm_key"]:
        return True
    a_no_year = a["norm_key_noyear"]
    b_no_year = b["norm_key_noyear"]
    if not a_no_year or len(a_no_year) < 4 or b_no_year != a_no_year:
        return False
    return a["norm_key"] == a_no_year or b["norm_key"] == b_no_year


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def compute_expires_at(
    *,
    ttl_days: int | None = None,
    expires_at: str | None = None,
    pinned: bool = False,
) -> str | None:
    if expires_at:
        raw = expires_at.strip()
        if len(raw) == 10:
            tz = ZoneInfo(settings.timezone)
            local_dt = datetime.strptime(raw, "%Y-%m-%d").replace(
                hour=23, minute=59, second=59, tzinfo=tz
            )
            return local_dt.astimezone(timezone.utc).isoformat()
        parsed = parse_iso(raw)
        if parsed is None:
            raise ValueError("Invalid expires_at format")
        return parsed.isoformat()

    if ttl_days is not None:
        if ttl_days < 1 or ttl_days > 3650:
            raise ValueError("ttl_days must be between 1 and 3650")
        return (datetime.now(timezone.utc) + timedelta(days=ttl_days)).isoformat()

    if pinned:
        return None

    return (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()


def library_subdir(media_type: str) -> Path:
    if media_type not in MEDIA_TYPE_MAP:
        raise ValueError(f"Unsupported media_type: {media_type}")
    return settings.local_library_root / MEDIA_TYPE_MAP[media_type]["local_subdir"]


def jellyfin_subdir(media_type: str) -> str:
    if media_type not in MEDIA_TYPE_MAP:
        raise ValueError(f"Unsupported media_type: {media_type}")
    return f"{settings.jellyfin_library_root}/{MEDIA_TYPE_MAP[media_type]['local_subdir']}"


def assert_safe_library_child(local_path: Path, media_type: str) -> Path:
    expected_parent = library_subdir(media_type).resolve()
    resolved = local_path.resolve()
    if resolved == expected_parent or resolved.parent != expected_parent:
        raise ValueError(
            f"Refusing unsafe path '{local_path}'; must be a direct child of '{expected_parent}'"
        )
    return resolved


def validate_remote_path(remote_path: str, media_type: str) -> str:
    if media_type not in MEDIA_TYPE_MAP:
        raise ValueError(f"Unsupported media_type: {media_type}")
    if not settings.rclone_remote:
        raise ValueError("rclone remote is not configured. Open Settings -> Connections first.")
    expected_prefix = f"{settings.rclone_remote}/{MEDIA_TYPE_MAP[media_type]['remote_subdir']}/"
    cleaned = remote_path.strip().rstrip("/")
    if not cleaned.startswith(expected_prefix):
        raise ValueError(f"remote_path must start with '{expected_prefix}'")
    rel = cleaned[len(expected_prefix) :]
    if not rel or "/" in rel or rel in {".", ".."}:
        raise ValueError("remote_path must point to a direct folder under Movies/ or Shows/")
    return cleaned


def validate_folder_name(name: str, label: str = "folder name") -> str:
    cleaned = (name or "").strip()
    if (
        not cleaned
        or cleaned in {".", ".."}
        or "/" in cleaned
        or "\\" in cleaned
        or "\x00" in cleaned
        or ".." in cleaned.split("/")
    ):
        raise ValueError(f"Invalid {label}: cannot be empty or contain '/', '\\\\', or '..'")
    return cleaned


def scan_local_folders(media_type: str) -> list[dict[str, str]]:
    parent = library_subdir(media_type)
    if not parent.exists():
        return []
    entries: list[dict[str, str]] = []
    for child in sorted(parent.iterdir(), key=lambda p: p.name.lower()):
        if not child.is_dir() or child.name.startswith("."):
            continue
        entries.append(
            {
                "name": child.name,
                "path": str(child),
                "norm_key": normalize_title_key(child.name, strip_year=False),
                "norm_key_noyear": normalize_title_key(child.name, strip_year=True),
            }
        )
    return entries
