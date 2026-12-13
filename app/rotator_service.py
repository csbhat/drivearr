from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import shutil
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from .config import MEDIA_TYPE_MAP, settings
from .db import Database, utc_now_iso
from .jellyfin_client import JellyfinClient, extract_year_from_name
from .notifier import send_notification
from .poster_service import PosterService, make_cache_key
from .rclone_client import (
    VIDEO_EXTENSIONS,
    JobCancelledError,
    RcloneClient,
    clean_display_title,
    compute_dir_size,
    inspect_local_folder,
    normalize_title_key,
)

logger = logging.getLogger("drivearr.service")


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


def _titles_fuzzy_match(a: dict[str, Any], b: dict[str, Any]) -> bool:
    if a["norm_key"] and b["norm_key"] == a["norm_key"]:
        return True
    a_no_year = a["norm_key_noyear"]
    b_no_year = b["norm_key_noyear"]
    if not a_no_year or len(a_no_year) < 4 or b_no_year != a_no_year:
        return False
    return a["norm_key"] == a_no_year or b["norm_key"] == b_no_year


def _parse_iso(value: str | None) -> datetime | None:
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
        parsed = _parse_iso(raw)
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


class RotatorService:
    """Core orchestration for Drive catalog, imports, rotation lifecycle, and safety-guarded expiry."""

    def __init__(
        self,
        db: Database,
        rclone: RcloneClient,
        jellyfin: JellyfinClient,
        posters: PosterService | None = None,
    ) -> None:
        self.db = db
        self.rclone = rclone
        self.jellyfin = jellyfin
        self.posters = posters or PosterService(db, rclone, jellyfin)
        self._expiry_lock = asyncio.Lock()
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._job_tasks: dict[str, asyncio.Task[Any]] = {}
        self._warming_keys: set[str] = set()
        self._last_sync_result: dict[str, Any] | None = None

    def _log(self, level: str, event_type: str, title: str, details: str = "") -> None:
        try:
            self.db.log_activity(level=level, event_type=event_type, title=title, details=details)
        except Exception as exc:
            logger.debug("Activity log write failed: %s", exc)

    def _spawn(self, coro: Any, *, job_key: str | None = None) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        if job_key:
            self._job_tasks[job_key] = task

            def _cleanup(done: asyncio.Task[Any], key: str = job_key) -> None:
                if self._job_tasks.get(key) is done:
                    self._job_tasks.pop(key, None)

            task.add_done_callback(_cleanup)
        return task

    @staticmethod
    def _library_subdir(media_type: str) -> Path:
        if media_type not in MEDIA_TYPE_MAP:
            raise ValueError(f"Unsupported media_type: {media_type}")
        return settings.local_library_root / MEDIA_TYPE_MAP[media_type]["local_subdir"]

    @staticmethod
    def _jellyfin_subdir(media_type: str) -> str:
        if media_type not in MEDIA_TYPE_MAP:
            raise ValueError(f"Unsupported media_type: {media_type}")
        return f"{settings.jellyfin_library_root}/{MEDIA_TYPE_MAP[media_type]['local_subdir']}"

    def _assert_safe_library_child(self, local_path: Path, media_type: str) -> Path:
        expected_parent = self._library_subdir(media_type).resolve()
        resolved = local_path.resolve()
        if resolved == expected_parent or resolved.parent != expected_parent:
            raise ValueError(
                f"Refusing unsafe path '{local_path}'; must be a direct child of '{expected_parent}'"
            )
        return resolved

    def _validate_remote_path(self, remote_path: str, media_type: str) -> str:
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

    def _scan_local_folders(self, media_type: str) -> list[dict[str, str]]:
        parent = self._library_subdir(media_type)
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

    def _purge_mismatched_metadata(
        self,
        *,
        remote_by_type: dict[str, list[dict[str, Any]]] | None = None,
        local_by_type: dict[str, list[dict[str, str]]] | None = None,
    ) -> None:
        """Delete cached metadata rows/posters whose media_type disagrees with current folder location."""
        rows = self.db.list_all_media_metadata()
        if not rows:
            return

        active_rot_keys = {
            make_cache_key(r["media_type"], r["folder_name"])
            for r in self.db.list_rotations(("queued", "importing", "active", "removing"))
        }
        has_all_remote = bool(remote_by_type and set(MEDIA_TYPE_MAP).issubset(remote_by_type.keys()))
        remote_names = {
            mt: {it["folder_name"] for it in remote_by_type.get(mt, [])}
            for mt in MEDIA_TYPE_MAP
        } if has_all_remote and remote_by_type else {}
        local_names = {
            mt: {e["name"] for e in local_by_type.get(mt, [])}
            for mt in MEDIA_TYPE_MAP
        } if local_by_type else {}

        stale_keys: list[str] = []
        for row in rows:
            mt = row.get("media_type")
            ckey = row["cache_key"]
            if mt not in MEDIA_TYPE_MAP:
                stale_keys.append(ckey)
                continue
            opp = "tv" if mt == "movie" else "movie"
            opp_remote_prefix = f"{settings.rclone_remote}/{MEDIA_TYPE_MAP[opp]['remote_subdir']}/"
            opp_local_prefix = f"{self._library_subdir(opp)}/"
            rpath = str(row.get("remote_path") or "")
            lpath = str(row.get("local_path") or "")
            if (rpath and rpath.startswith(opp_remote_prefix)) or (lpath and lpath.startswith(opp_local_prefix)):
                stale_keys.append(ckey)
                continue

            if has_all_remote and ckey not in active_rot_keys:
                fname = row.get("folder_name") or ""
                exists_in_mt = (fname in remote_names[mt]) or (fname in local_names.get(mt, set()))
                exists_in_opp = (fname in remote_names[opp]) or (fname in local_names.get(opp, set()))
                if not exists_in_mt and exists_in_opp:
                    stale_keys.append(ckey)

        if stale_keys:
            self.posters.purge_cache_entries(stale_keys)

    def _metadata_lookup_maps(self) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
        rows = self.db.list_all_media_metadata()
        by_key = {r["cache_key"]: r for r in rows}
        by_remote = {r["remote_path"]: r for r in rows if r.get("remote_path")}
        by_local = {r["local_path"]: r for r in rows if r.get("local_path")}
        return by_key, by_remote, by_local

    def _build_metadata_fields(
        self,
        *,
        media_type: str,
        folder_name: str,
        fallback_title: str,
        local_path: str | None,
        remote_path: str | None,
        jellyfin_paths: list[str],
        artwork_rel: str | None,
        jf_items: list[dict[str, Any]],
        meta_maps: tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, dict[str, Any]]],
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        by_key, by_remote, by_local = meta_maps
        cache_key = make_cache_key(media_type, folder_name)
        meta = by_key.get(cache_key)
        if meta is None and remote_path:
            cand = by_remote.get(remote_path)
            if cand and cand.get("media_type") == media_type:
                meta = cand
        if meta is None and local_path:
            cand = by_local.get(local_path)
            if cand and cand.get("media_type") == media_type:
                meta = cand

        jf_item = self.jellyfin.match_library_item(
            jf_items,
            jellyfin_paths=jellyfin_paths,
            media_type=media_type,
            title_hint=fallback_title,
            folder_name=folder_name,
        )

        folder_year = extract_year_from_name(folder_name)
        if (
            meta
            and not jf_item
            and folder_year is not None
            and meta.get("production_year") is not None
            and abs(int(meta["production_year"]) - folder_year) > 1
        ):
            meta = None

        title = (jf_item.get("Name") if jf_item else None) or (meta.get("title") if meta else None) or fallback_title
        production_year = (
            (jf_item.get("ProductionYear") if jf_item else None)
            or (meta.get("production_year") if meta else None)
            or folder_year
        )
        overview = (jf_item.get("Overview") if jf_item else None) or (meta.get("overview") if meta else None)
        jellyfin_item_id = (
            (str(jf_item["Id"]) if jf_item and jf_item.get("Id") else None)
            or (meta.get("jellyfin_item_id") if meta else None)
        )

        cached_file = self.posters.resolve_cached_file(meta)
        has_jf_img = bool(jf_item and jf_item.get("ImageTags", {}).get("Primary"))
        effective_art_rel = artwork_rel or (meta.get("remote_artwork_rel") if meta else None)
        has_local_dir = bool(local_path and Path(local_path).is_dir())
        has_tmdb = bool(settings.tmdb_api_key)
        cached_none = bool(meta and meta.get("poster_source") == "none" and not cached_file)

        poster_url: str | None = None
        if cached_file or has_jf_img or effective_art_rel or has_local_dir or (has_tmdb and not cached_none):
            qs_params: dict[str, str] = {
                "media_type": media_type,
                "folder_name": folder_name,
            }
            if local_path:
                qs_params["local_path"] = local_path
            if remote_path:
                qs_params["remote_path"] = remote_path
            if effective_art_rel:
                qs_params["artwork_rel"] = effective_art_rel
            if meta and meta.get("updated_at"):
                qs_params["v"] = str(meta["updated_at"])
            poster_url = f"/api/posters/{cache_key}?{urlencode(qs_params)}"

        warm_spec: dict[str, Any] | None = None
        needs_warm = (
            (has_jf_img and (not cached_file or (meta and meta.get("poster_source") != "jellyfin")))
            or (jf_item and (not meta or not meta.get("overview")))
            or ((effective_art_rel or has_tmdb) and not cached_file and not cached_none)
            or (
                has_tmdb
                and not cached_none
                and (not meta or (meta.get("poster_source") != "tmdb" and not meta.get("overview")))
            )
        )
        if needs_warm and cache_key not in self._warming_keys:
            warm_spec = {
                "cache_key": cache_key,
                "media_type": media_type,
                "folder_name": folder_name,
                "local_path": Path(local_path) if local_path else None,
                "remote_path": remote_path,
                "jellyfin_paths": jellyfin_paths,
                "artwork_rel": effective_art_rel,
                "jf_item": jf_item,
            }

        user_data = (jf_item.get("UserData") or {}) if jf_item else {}
        played = bool(user_data.get("Played"))
        raw_pct = user_data.get("PlayedPercentage")
        played_percentage = round(float(raw_pct), 1) if raw_pct is not None else None
        last_played_at = str(user_data["LastPlayedDate"]) if user_data.get("LastPlayedDate") else None

        return {
            "cache_key": cache_key,
            "metadata_title": title,
            "production_year": production_year,
            "overview": overview,
            "jellyfin_item_id": jellyfin_item_id,
            "poster_url": poster_url,
            "played": played,
            "played_percentage": played_percentage,
            "last_played_at": last_played_at,
        }, warm_spec

    def _schedule_poster_warm(self, specs: list[dict[str, Any]]) -> None:
        fresh = [s for s in specs if s["cache_key"] not in self._warming_keys]
        if not fresh:
            return
        for s in fresh:
            self._warming_keys.add(s["cache_key"])

        async def _run() -> None:
            try:
                await asyncio.gather(
                    *(
                        self.posters.ensure_cached(
                            media_type=s["media_type"],
                            folder_name=s["folder_name"],
                            local_path=s["local_path"],
                            remote_path=s["remote_path"],
                            jellyfin_paths=s["jellyfin_paths"],
                            artwork_rel=s["artwork_rel"],
                            jf_item=s["jf_item"],
                        )
                        for s in fresh
                    ),
                    return_exceptions=True,
                )
            finally:
                for s in fresh:
                    self._warming_keys.discard(s["cache_key"])

        self._spawn(_run())

    def enrich_rotation(
        self,
        row: dict[str, Any],
        *,
        jf_items: list[dict[str, Any]] | None = None,
        meta_maps: tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, dict[str, Any]]] | None = None,
    ) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        expires_dt = _parse_iso(row.get("expires_at"))
        pinned = bool(row.get("pinned"))
        days_remaining: float | None = None
        leaving_soon = False
        is_expired = False

        if expires_dt is not None:
            delta_seconds = (expires_dt - now).total_seconds()
            days_remaining = round(delta_seconds / 86400.0, 2)
            if row["status"] == "active" and not pinned:
                if delta_seconds <= 0:
                    is_expired = True
                if delta_seconds <= settings.leaving_soon_days * 86400:
                    leaving_soon = True

        progress: dict[str, Any] | None = None
        raw_progress = row.get("progress_json")
        if raw_progress:
            try:
                progress = json.loads(raw_progress)
            except json.JSONDecodeError:
                progress = None

        local_summary: dict[str, Any] | None = None
        verified_local = False
        if row.get("status") == "active" and row.get("local_path"):
            local_summary = inspect_local_folder(Path(row["local_path"]))
            verified_local = bool(local_summary.get("verified_local"))

        enriched: dict[str, Any] = {
            **row,
            "pinned": pinned,
            "adopted": bool(row.get("adopted")),
            "days_remaining": days_remaining,
            "leaving_soon": leaving_soon,
            "is_expired": is_expired,
            "verified_local": verified_local,
            "local_summary": local_summary,
            "progress": progress,
            "played": False,
            "played_percentage": None,
            "last_played_at": None,
        }
        if jf_items is not None or meta_maps is not None:
            maps = meta_maps or self._metadata_lookup_maps()
            meta_fields, _ = self._build_metadata_fields(
                media_type=row["media_type"],
                folder_name=row["folder_name"],
                fallback_title=row["title"],
                local_path=row.get("local_path"),
                remote_path=row.get("remote_path"),
                jellyfin_paths=[row["jellyfin_path"]] if row.get("jellyfin_path") else [],
                artwork_rel=None,
                jf_items=jf_items or [],
                meta_maps=maps,
            )
            enriched.update(meta_fields)
        return enriched

    def enrich_export(self, row: dict[str, Any]) -> dict[str, Any]:
        progress: dict[str, Any] | None = None
        raw_progress = row.get("progress_json")
        if raw_progress:
            try:
                progress = json.loads(raw_progress)
            except json.JSONDecodeError:
                progress = None

        return {
            **row,
            "pinned": bool(row.get("pinned")),
            "verified_remote": bool(row.get("verified_remote")),
            "progress": progress,
        }

    def _make_progress_cb(self, update_fn: Any, record_id: int) -> Any:
        last_update = 0.0

        async def on_progress(stats: dict[str, Any]) -> None:
            nonlocal last_update
            now = asyncio.get_running_loop().time()
            is_complete = (
                stats.get("total_bytes", 0) > 0
                and stats.get("bytes_transferred", 0) >= stats.get("total_bytes", 0)
            )
            if not is_complete and now - last_update < 0.8:
                return
            last_update = now
            pct = stats.get("percent", 0.0)
            speed_mib = stats.get("speed_bps", 0.0) / (1024 * 1024)
            eta = stats.get("eta_seconds")
            eta_part = f" · ETA {eta}s" if eta is not None else ""
            text = f"{pct:.0f}% · {speed_mib:.1f} MiB/s{eta_part}"
            update_fn(
                record_id,
                progress_text=text,
                progress_json=json.dumps(stats),
                size_bytes=stats.get("total_bytes") or 0,
            )

        return on_progress

    async def get_local_library(
        self,
        *,
        media_type: str = "all",
        query: str = "",
        force_refresh: bool = False,
    ) -> list[dict[str, Any]]:
        types = list(MEDIA_TYPE_MAP) if media_type == "all" else [media_type]
        if any(t not in MEDIA_TYPE_MAP for t in types):
            raise ValueError(f"Unsupported media_type: {media_type}")

        remote_by_type: dict[str, list[dict[str, Any]]] = {mt: [] for mt in types}
        if settings.rclone_remote:
            fetched, jf_items = await asyncio.gather(
                asyncio.gather(*(self.rclone.list_category(mt, force_refresh=force_refresh) for mt in types)),
                self.jellyfin.get_library_index(force_refresh=force_refresh),
            )
            for mt, items in zip(types, fetched):
                remote_by_type[mt] = items
        else:
            jf_items = await self.jellyfin.get_library_index(force_refresh=force_refresh)

        local_by_type = {mt: self._scan_local_folders(mt) for mt in MEDIA_TYPE_MAP}
        self._purge_mismatched_metadata(remote_by_type=remote_by_type, local_by_type=local_by_type)

        meta_maps = self._metadata_lookup_maps()
        active_rotations = self.db.list_rotations(("queued", "importing", "active", "removing"))
        rot_by_local = {
            r["local_path"]: self.enrich_rotation(r, jf_items=jf_items, meta_maps=meta_maps)
            for r in active_rotations
        }

        all_exports = self.db.list_exports()
        seen_export_locals: set[str] = set()
        latest_export_by_local: dict[str, dict[str, Any]] = {}
        for exp in all_exports:
            exp_local = exp["local_path"]
            if exp_local in seen_export_locals:
                continue
            seen_export_locals.add(exp_local)
            exp_status = exp["status"]
            if exp_status not in ("queued", "exporting"):
                if exp_local in rot_by_local:
                    continue
                if exp_status == "completed" and exp.get("post_action") in ("delete_local", "keep_rotation"):
                    continue
            latest_export_by_local[exp_local] = self.enrich_export(exp)

        q_lower = query.strip().lower()
        results: list[dict[str, Any]] = []
        warm_specs: list[dict[str, Any]] = []

        for mt in types:
            local_entries = local_by_type[mt]
            remote_items = remote_by_type[mt]
            remote_subdir = MEDIA_TYPE_MAP[mt]["remote_subdir"]

            for entry in local_entries:
                fname = entry["name"]
                display = clean_display_title(fname)
                if q_lower and q_lower not in display.lower() and q_lower not in fname.lower():
                    continue

                lpath = Path(entry["path"])
                summary = await asyncio.to_thread(inspect_local_folder, lpath)

                exact_remote = next((r for r in remote_items if r["folder_name"] == fname), None)
                similar_remote_items: list[dict[str, Any]] = []
                for r in remote_items:
                    if r["folder_name"] == fname:
                        continue
                    if _titles_fuzzy_match(entry, r):
                        similar_remote_items.append(r)

                drive_matches: list[dict[str, Any]] = []
                if exact_remote:
                    drive_matches.append(
                        {
                            "folder_name": exact_remote["folder_name"],
                            "size_bytes": exact_remote.get("size_bytes", 0),
                            "file_count": exact_remote.get("file_count", 0),
                            "quality_tag": extract_quality_tag(
                                exact_remote["folder_name"], exact_remote.get("video_filenames")
                            ),
                            "match_type": "exact",
                        }
                    )
                for sr in similar_remote_items:
                    drive_matches.append(
                        {
                            "folder_name": sr["folder_name"],
                            "size_bytes": sr.get("size_bytes", 0),
                            "file_count": sr.get("file_count", 0),
                            "quality_tag": extract_quality_tag(
                                sr["folder_name"], sr.get("video_filenames")
                            ),
                            "match_type": "similar",
                        }
                    )

                if exact_remote:
                    drive_status = "on_drive_exact"
                elif similar_remote_items:
                    drive_status = "on_drive_similar"
                else:
                    drive_status = "local_only"

                target_remote = f"{settings.rclone_remote}/{remote_subdir}/{fname}"
                jf_path = f"{self._jellyfin_subdir(mt)}/{fname}"
                resolved_remote = (
                    exact_remote["remote_path"]
                    if exact_remote
                    else (similar_remote_items[0]["remote_path"] if similar_remote_items else None)
                )
                resolved_artwork = (
                    exact_remote.get("artwork_rel")
                    if exact_remote
                    else (similar_remote_items[0].get("artwork_rel") if similar_remote_items else None)
                )
                meta_fields, warm_spec = self._build_metadata_fields(
                    media_type=mt,
                    folder_name=fname,
                    fallback_title=display,
                    local_path=entry["path"],
                    remote_path=resolved_remote,
                    jellyfin_paths=[jf_path],
                    artwork_rel=resolved_artwork,
                    jf_items=jf_items,
                    meta_maps=meta_maps,
                )
                if warm_spec:
                    warm_specs.append(warm_spec)

                results.append(
                    {
                        "media_type": mt,
                        "folder_name": fname,
                        "display_title": meta_fields["metadata_title"],
                        "local_path": entry["path"],
                        "target_remote_path": target_remote,
                        "size_bytes": summary["total_bytes"],
                        "file_count": summary["total_files"],
                        "video_count": summary["video_count"],
                        "subtitle_count": summary["subtitle_count"],
                        "artwork_count": summary["artwork_count"],
                        "nfo_count": summary["nfo_count"],
                        "has_partial": summary["has_partial"],
                        "quality_tag": extract_quality_tag(fname, summary.get("video_filenames")),
                        "drive_status": drive_status,
                        "matched_drive_folders": [m["folder_name"] for m in drive_matches],
                        "drive_matches": drive_matches,
                        "remote_size_bytes": exact_remote["size_bytes"] if exact_remote else 0,
                        "rotation": rot_by_local.get(entry["path"]),
                        "export_job": latest_export_by_local.get(entry["path"]),
                        **meta_fields,
                    }
                )

        if warm_specs:
            self._schedule_poster_warm(warm_specs)
        results.sort(key=lambda x: x["display_title"].lower())
        return results

    def _resolve_target_drive_folder_name(self, raw_target: str, media_type: str) -> str:
        raw = (raw_target or "").strip().rstrip("/")
        if not raw:
            raise ValueError("target_drive_folder cannot be empty")
        remote_subdir = MEDIA_TYPE_MAP[media_type]["remote_subdir"]
        prefix = f"{settings.rclone_remote}/{remote_subdir}/"
        if settings.rclone_remote and raw.startswith(prefix):
            raw = raw[len(prefix) :]
        return self._validate_folder_name(raw, "target_drive_folder")

    async def _link_existing_drive_export(
        self,
        *,
        local_folder_name: str,
        resolved_local: Path,
        media_type: str,
        post_action: str,
        resolved_expires: str | None,
        pinned: bool,
        target_drive_folder: str | None,
        summary: dict[str, Any],
    ) -> dict[str, Any]:
        remote_subdir = MEDIA_TYPE_MAP[media_type]["remote_subdir"]
        link_folder_name = (
            self._resolve_target_drive_folder_name(target_drive_folder, media_type)
            if (target_drive_folder and target_drive_folder.strip())
            else local_folder_name
        )
        remote_path = self._validate_remote_path(
            f"{settings.rclone_remote}/{remote_subdir}/{link_folder_name}",
            media_type,
        )
        self.rclone.validate_remote_child_path(remote_path)

        # Verify existing Drive folder via rclone lsjson (no upload invoked)
        if post_action == "delete_local":
            try:
                ok, verify_msg = await self.rclone.verify_local_backed_up_on_remote(resolved_local, remote_path)
            except Exception as exc:
                raise ValueError(f"Drive verification failed (local copy preserved): {exc}") from exc
            if not ok:
                raise ValueError(f"Drive verification failed (local copy preserved): {verify_msg}")
        else:
            try:
                remote_files = await self.rclone.list_remote_files(remote_path)
            except Exception as exc:
                raise ValueError(f"Drive folder verification failed for '{link_folder_name}': {exc}") from exc
            if not remote_files:
                raise ValueError(f"No non-empty files found on remote '{remote_path}'")

        now_iso = utc_now_iso()
        local_str = str(resolved_local) if post_action != "delete_local" else None
        self.db.upsert_media_metadata(
            cache_key=make_cache_key(media_type, link_folder_name),
            media_type=media_type,
            folder_name=link_folder_name,
            local_path=local_str,
            remote_path=remote_path,
        )
        if link_folder_name != local_folder_name:
            self.db.upsert_media_metadata(
                cache_key=make_cache_key(media_type, local_folder_name),
                media_type=media_type,
                folder_name=local_folder_name,
                local_path=local_str,
                remote_path=remote_path,
            )

        if post_action == "keep_rotation":
            existing_rot = self.db.get_active_by_local_path(str(resolved_local))
            if existing_rot:
                self.db.update_rotation(
                    existing_rot["id"],
                    remote_path=remote_path,
                    expires_at=resolved_expires,
                    pinned=1 if pinned else 0,
                    size_bytes=summary["total_bytes"],
                    last_error=None,
                )
            else:
                self.db.create_rotation(
                    media_type=media_type,
                    title=clean_display_title(local_folder_name),
                    folder_name=local_folder_name,
                    remote_path=remote_path,
                    local_path=str(resolved_local),
                    jellyfin_path=f"{self._jellyfin_subdir(media_type)}/{local_folder_name}",
                    expires_at=resolved_expires,
                    pinned=pinned,
                    status="active",
                    size_bytes=summary["total_bytes"],
                    adopted=True,
                    progress_text=f"Linked existing Drive copy ({link_folder_name})",
                )
            await self.sync_leaving_soon()
            done_label = f"Linked existing Drive copy ({link_folder_name}) · Kept in rotation"
        elif post_action == "delete_local":
            await self.posters.snapshot_before_delete(
                media_type=media_type,
                folder_name=local_folder_name,
                local_path=resolved_local,
                remote_path=remote_path,
                jellyfin_path=f"{self._jellyfin_subdir(media_type)}/{local_folder_name}",
            )
            if resolved_local.exists():
                await asyncio.to_thread(shutil.rmtree, resolved_local)
            existing_rot = self.db.get_active_by_local_path(str(resolved_local))
            if existing_rot:
                self.db.update_rotation(
                    existing_rot["id"],
                    status="removed",
                    removed_at=now_iso,
                    progress_text="Linked existing Drive copy & deleted locally",
                    last_error=None,
                )
                await self.sync_leaving_soon()
            await self.jellyfin.refresh_library()
            done_label = f"Verified existing Drive copy ({link_folder_name}) · Deleted locally"
        else:
            done_label = f"Linked existing Drive copy ({link_folder_name}) (kept local)"

        row = self.db.create_export(
            media_type=media_type,
            title=clean_display_title(local_folder_name),
            folder_name=local_folder_name,
            local_path=str(resolved_local),
            remote_path=remote_path,
            post_action=post_action,
            expires_at=resolved_expires,
            pinned=pinned if post_action == "keep_rotation" else False,
            size_bytes=summary["total_bytes"],
            status="completed",
            progress_text=done_label,
            progress_json=None,
        )
        completed = self.db.update_export(
            row["id"],
            verified_remote=1,
            completed_at=now_iso,
            last_error=None,
        ) or row
        title = clean_display_title(local_folder_name)
        self._log("success", "export", f"Linked existing Drive copy: {title}", f"{remote_path} · {done_label}")
        return self.enrich_export(completed)

    async def start_export(
        self,
        *,
        local_folder_name: str,
        media_type: str,
        post_action: str = "keep_local",
        ttl_days: int | None = None,
        expires_at: str | None = None,
        pinned: bool = False,
        conflict_mode: str = "separate",
        target_drive_folder: str | None = None,
        replace_remote_folder: str | None = None,
    ) -> dict[str, Any]:
        if media_type not in MEDIA_TYPE_MAP:
            raise ValueError(f"Unsupported media_type: {media_type}")
        if post_action not in {"keep_local", "keep_rotation", "delete_local"}:
            raise ValueError(f"Unsupported post_action: {post_action}")
        if conflict_mode not in {"separate", "replace", "link"}:
            raise ValueError(f"Unsupported conflict_mode: {conflict_mode}")
        if "/" in local_folder_name or local_folder_name in {"", ".", ".."}:
            raise ValueError("Invalid local_folder_name")

        local_path = self._library_subdir(media_type) / local_folder_name
        resolved_local = self._assert_safe_library_child(local_path, media_type)
        if not resolved_local.is_dir():
            raise ValueError(f"Local folder '{resolved_local}' does not exist")

        if self.db.get_active_export_by_local_path(str(resolved_local)):
            raise ValueError(f"'{local_folder_name}' is already being exported")
        active_rot = self.db.get_active_by_local_path(str(resolved_local))
        if active_rot and active_rot["status"] in {"importing", "removing"}:
            raise ValueError(f"'{local_folder_name}' is currently '{active_rot['status']}'")

        summary = await asyncio.to_thread(inspect_local_folder, resolved_local)
        if summary["total_files"] <= 0:
            raise ValueError(f"No exportable files found in '{local_folder_name}' (excluding .partial and junk)")

        resolved_expires = (
            compute_expires_at(ttl_days=ttl_days, expires_at=expires_at, pinned=pinned)
            if post_action == "keep_rotation"
            else None
        )

        effective_mode = conflict_mode
        if effective_mode == "separate" and replace_remote_folder and replace_remote_folder.strip():
            effective_mode = "replace"

        if effective_mode == "link":
            return await self._link_existing_drive_export(
                local_folder_name=local_folder_name,
                resolved_local=resolved_local,
                media_type=media_type,
                post_action=post_action,
                resolved_expires=resolved_expires,
                pinned=pinned,
                target_drive_folder=target_drive_folder or replace_remote_folder,
                summary=summary,
            )

        remote_subdir = MEDIA_TYPE_MAP[media_type]["remote_subdir"]
        clean_replace: str | None = None
        replace_candidate_raw = (target_drive_folder or replace_remote_folder or "").strip()
        if effective_mode == "replace" and replace_candidate_raw:
            candidate = self._resolve_target_drive_folder_name(replace_candidate_raw, media_type)
            if candidate != local_folder_name:
                replace_remote_path = self._validate_remote_path(
                    f"{settings.rclone_remote}/{remote_subdir}/{candidate}",
                    media_type,
                )
                self.rclone.validate_remote_child_path(replace_remote_path)
                for rot in self.db.list_rotations(("queued", "importing", "active", "removing")):
                    if rot["remote_path"] == replace_remote_path:
                        raise ValueError(
                            f"Cannot replace Drive folder '{candidate}': active rotation '{rot['folder_name']}' ({rot['status']}) currently points to it"
                        )
                for exp in self.db.list_exports(("queued", "exporting")):
                    if exp["remote_path"] == replace_remote_path:
                        raise ValueError(
                            f"Cannot replace Drive folder '{candidate}': export job '{exp['folder_name']}' is {exp['status']}"
                        )
                clean_replace = candidate

        remote_path = f"{settings.rclone_remote}/{remote_subdir}/{local_folder_name}"
        initial_progress = {
            "bytes_transferred": 0,
            "total_bytes": summary["total_bytes"],
            "percent": 0.0,
            "speed_bps": 0.0,
            "eta_seconds": None,
            "transfers": 0,
            "total_transfers": summary["total_files"],
        }

        row = self.db.create_export(
            media_type=media_type,
            title=clean_display_title(local_folder_name),
            folder_name=local_folder_name,
            local_path=str(resolved_local),
            remote_path=remote_path,
            replace_remote_folder=clean_replace,
            post_action=post_action,
            expires_at=resolved_expires,
            pinned=pinned if post_action == "keep_rotation" else False,
            size_bytes=summary["total_bytes"],
            status="queued",
            progress_text="Queued (waiting for transfer slot)...",
            progress_json=json.dumps(initial_progress),
        )
        export_key = f"export:{row['id']}"
        self.rclone.clear_cancelled(export_key)
        replace_note = f", replacing '{clean_replace}'" if clean_replace else ""
        self._log("info", "export", f"Queued export: {row['title']}", f"{remote_path} ({post_action}{replace_note})")
        self._spawn(
            self._run_export_task(
                export_id=row["id"],
                media_type=media_type,
                local_path=resolved_local,
                remote_path=remote_path,
                post_action=post_action,
                expires_at=resolved_expires,
                pinned=pinned,
                replace_remote_folder=clean_replace,
            ),
            job_key=export_key,
        )
        return self.enrich_export(row)

    async def _run_export_task(
        self,
        *,
        export_id: int,
        media_type: str,
        local_path: Path,
        remote_path: str,
        post_action: str,
        expires_at: str | None,
        pinned: bool,
        replace_remote_folder: str | None = None,
    ) -> None:
        export_key = f"export:{export_id}"
        progress_cb = self._make_progress_cb(self.db.update_export, export_id)

        def _mark_started() -> None:
            self.db.update_export(
                export_id,
                status="exporting",
                progress_text="Starting rclone upload...",
                last_error=None,
            )

        try:
            await self.rclone.export_folder(
                local_path,
                remote_path,
                progress_cb=progress_cb,
                job_id=export_key,
                on_started=_mark_started,
            )
            if self.rclone.is_cancelled(export_key):
                raise JobCancelledError("Cancelled by user")
            self.db.update_export(export_id, progress_text="Verifying upload on Drive...")

            ok, verify_msg = await self.rclone.verify_all_local_files_on_remote(local_path, remote_path)
            if not ok:
                err_msg = f"Post-export verification failed (local copy preserved): {verify_msg}"
                self.db.update_export(
                    export_id,
                    status="failed",
                    verified_remote=0,
                    progress_text="Verification failed",
                    progress_json=None,
                    last_error=err_msg,
                )
                self._notify(
                    f"Export Failed: {local_path.name}",
                    f"{local_path.name}: {err_msg[:300]}",
                    priority="high",
                )
                self._log("error", "export", f"Export failed: {local_path.name}", err_msg)
                return

            await self.rclone.invalidate_cache(media_type)
            now_iso = utc_now_iso()
            summary = await asyncio.to_thread(inspect_local_folder, local_path)

            replaced_note = ""
            if replace_remote_folder and replace_remote_folder != local_path.name:
                remote_subdir = MEDIA_TYPE_MAP[media_type]["remote_subdir"]
                old_remote_path = f"{settings.rclone_remote}/{remote_subdir}/{replace_remote_folder}"
                self.db.update_export(
                    export_id,
                    progress_text=f"Purging replaced Drive folder '{replace_remote_folder}'...",
                )
                await self.rclone.delete_remote_folder(old_remote_path)
                self.db.cleanup_purged_remote(
                    remote_path=old_remote_path,
                    cache_key=make_cache_key(media_type, replace_remote_folder),
                    delete_inactive_rotations=True,
                )
                await self.rclone.invalidate_cache(media_type)
                self._log(
                    "info",
                    "export",
                    f"Replaced Drive folder: {replace_remote_folder}",
                    f"Uploaded & verified '{local_path.name}', then purged '{old_remote_path}'",
                )
                replaced_note = f" · Replaced '{replace_remote_folder}'"

            if post_action == "keep_rotation":
                existing_rot = self.db.get_active_by_local_path(str(local_path))
                if existing_rot:
                    self.db.update_rotation(
                        existing_rot["id"],
                        remote_path=remote_path,
                        expires_at=expires_at,
                        pinned=1 if pinned else 0,
                        size_bytes=summary["total_bytes"],
                        last_error=None,
                    )
                else:
                    self.db.create_rotation(
                        media_type=media_type,
                        title=clean_display_title(local_path.name),
                        folder_name=local_path.name,
                        remote_path=remote_path,
                        local_path=str(local_path),
                        jellyfin_path=f"{self._jellyfin_subdir(media_type)}/{local_path.name}",
                        expires_at=expires_at,
                        pinned=pinned,
                        status="active",
                        size_bytes=summary["total_bytes"],
                        adopted=True,
                        progress_text="Exported & added to rotation",
                    )
                await self.sync_leaving_soon()
                done_label = "Verified on Drive · Kept in rotation"
            elif post_action == "delete_local":
                resolved = self._assert_safe_library_child(local_path, media_type)
                await self.posters.snapshot_before_delete(
                    media_type=media_type,
                    folder_name=local_path.name,
                    local_path=resolved,
                    remote_path=remote_path,
                    jellyfin_path=f"{self._jellyfin_subdir(media_type)}/{local_path.name}",
                )
                if resolved.exists():
                    await asyncio.to_thread(shutil.rmtree, resolved)
                existing_rot = self.db.get_active_by_local_path(str(resolved))
                if existing_rot:
                    self.db.update_rotation(
                        existing_rot["id"],
                        status="removed",
                        removed_at=now_iso,
                        progress_text="Exported & deleted locally",
                        last_error=None,
                    )
                    await self.sync_leaving_soon()
                await self.jellyfin.refresh_library()
                done_label = "Verified on Drive · Deleted locally"
            else:
                done_label = "Verified on Drive (kept local)"
            if replaced_note:
                done_label = f"{done_label}{replaced_note}"

            self.db.update_export(
                export_id,
                status="completed",
                verified_remote=1,
                size_bytes=summary["total_bytes"],
                progress_text=done_label,
                progress_json=None,
                completed_at=now_iso,
                last_error=None,
            )
            title = clean_display_title(local_path.name)
            size_gib = summary["total_bytes"] / (1024 ** 3)
            self._notify(
                f"Export Completed: {title}",
                f"{title} ({size_gib:.2f} GiB) uploaded to Drive. Post-action: {done_label}.",
            )
            self._log("success", "export", f"Export completed: {title}", f"{size_gib:.2f} GiB · {done_label}")
        except (JobCancelledError, asyncio.CancelledError):
            logger.info("Export cancelled for %s (%s -> %s)", export_id, local_path, remote_path)
            self.db.update_export(
                export_id,
                status="cancelled",
                verified_remote=0,
                progress_text="Cancelled",
                progress_json=None,
                last_error=None,
            )
            self._log("warning", "export", f"Export cancelled: {local_path.name}", remote_path)
        except Exception as exc:
            logger.exception("Export failed for %s -> %s", local_path, remote_path)
            self.db.update_export(
                export_id,
                status="failed",
                verified_remote=0,
                progress_text="Failed",
                progress_json=None,
                last_error=str(exc),
            )
            title = clean_display_title(local_path.name)
            self._notify(
                f"Export Failed: {title}",
                f"{title}: {str(exc)[:300]}",
                priority="high",
            )
            self._log("error", "export", f"Export failed: {title}", str(exc))

    def _catalog_lookup_context(
        self, jf_items: list[dict[str, Any]]
    ) -> tuple[
        tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, dict[str, Any]]],
        dict[str, dict[str, Any]],
        dict[str, dict[str, Any]],
    ]:
        meta_maps = self._metadata_lookup_maps()
        active_rows = self.db.list_rotations(("queued", "importing", "active", "removing"))
        by_local_path = {
            r["local_path"]: self.enrich_rotation(r, jf_items=jf_items, meta_maps=meta_maps)
            for r in active_rows
        }
        by_remote_path = {r["remote_path"]: v for r, v in zip(active_rows, by_local_path.values())}
        return meta_maps, by_local_path, by_remote_path

    def _build_catalog_item_record(
        self,
        item: dict[str, Any],
        *,
        by_local_path: dict[str, dict[str, Any]],
        by_remote_path: dict[str, dict[str, Any]],
        local_entries: list[dict[str, str]],
        jf_items: list[dict[str, Any]],
        meta_maps: tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, dict[str, Any]]],
    ) -> dict[str, Any]:
        mt = item["media_type"]
        folder_name = item["folder_name"]

        expected_local_path = str(self._library_subdir(mt) / folder_name)
        rotation = by_local_path.get(expected_local_path) or by_remote_path.get(item["remote_path"])
        exact_local = next((e for e in local_entries if e["name"] == folder_name), None)

        similar_locals: list[str] = []
        if not rotation and not exact_local:
            for e in local_entries:
                if str(self._library_subdir(mt) / e["name"]) in by_local_path:
                    continue
                if _titles_fuzzy_match(item, e):
                    similar_locals.append(e["name"])

        if rotation:
            local_status = "managed"
        elif exact_local:
            local_status = "unmanaged_exact"
        elif similar_locals:
            local_status = "unmanaged_similar"
        else:
            local_status = "remote_only"

        matched_folders = [exact_local["name"]] if exact_local else similar_locals
        jf_paths = [f"{self._jellyfin_subdir(mt)}/{folder_name}"]
        for mf in matched_folders:
            jf_paths.append(f"{self._jellyfin_subdir(mt)}/{mf}")

        resolved_local_for_art = (
            exact_local["path"]
            if exact_local
            else (str(self._library_subdir(mt) / matched_folders[0]) if matched_folders else None)
        )
        meta_fields, warm_spec = self._build_metadata_fields(
            media_type=mt,
            folder_name=folder_name,
            fallback_title=item["display_title"],
            local_path=resolved_local_for_art,
            remote_path=item["remote_path"],
            jellyfin_paths=jf_paths,
            artwork_rel=item.get("artwork_rel"),
            jf_items=jf_items,
            meta_maps=meta_maps,
        )

        quality_tag = extract_quality_tag(folder_name, item.get("video_filenames"))
        norm_title = normalize_title_key(
            meta_fields["metadata_title"] or item["display_title"],
            strip_year=True,
        ) or item.get("norm_key_noyear") or ""

        return {
            "entry": {
                "media_type": mt,
                "folder_name": folder_name,
                "display_title": meta_fields["metadata_title"],
                "raw_display_title": item["display_title"],
                "remote_path": item["remote_path"],
                "size_bytes": item.get("size_bytes", 0),
                "file_count": item.get("file_count", 0),
                "video_count": item.get("video_count", 0),
                "has_video": item.get("has_video", False),
                "quality_tag": quality_tag,
                "mod_time": item.get("mod_time"),
                "expected_local_path": expected_local_path,
                "local_status": local_status,
                "matched_local_folders": matched_folders,
                "rotation": rotation,
                **meta_fields,
            },
            "norm_title": norm_title,
            "prod_year": meta_fields.get("production_year"),
            "warm_spec": warm_spec,
        }

    async def get_catalog(
        self,
        *,
        media_type: str = "all",
        query: str = "",
        force_refresh: bool = False,
    ) -> list[dict[str, Any]]:
        if not settings.rclone_remote:
            return []
        if media_type == "all":
            remote_coro = self.rclone.list_all_categories(force_refresh=force_refresh)
        elif media_type in MEDIA_TYPE_MAP:
            remote_coro = self.rclone.list_category(media_type, force_refresh=force_refresh)
        else:
            raise ValueError(f"Unsupported media_type: {media_type}")

        remote_items, jf_items = await asyncio.gather(
            remote_coro,
            self.jellyfin.get_library_index(force_refresh=force_refresh),
        )

        local_by_type = {
            mt: self._scan_local_folders(mt)
            for mt in MEDIA_TYPE_MAP
        }
        remote_by_type_for_purge: dict[str, list[dict[str, Any]]] | None = None
        if not settings.rclone_remote:
            return []
        if media_type == "all":
            remote_by_type_for_purge = {
                mt: [it for it in remote_items if it["media_type"] == mt]
                for mt in MEDIA_TYPE_MAP
            }
        self._purge_mismatched_metadata(
            remote_by_type=remote_by_type_for_purge,
            local_by_type=local_by_type,
        )

        meta_maps, by_local_path, by_remote_path = self._catalog_lookup_context(jf_items)

        q_lower = query.strip().lower()
        built_items: list[dict[str, Any]] = []
        warm_specs: list[dict[str, Any]] = []
        for item in remote_items:
            built_items.append(
                self._build_catalog_item_record(
                    item,
                    by_local_path=by_local_path,
                    by_remote_path=by_remote_path,
                    local_entries=local_by_type[item["media_type"]],
                    jf_items=jf_items,
                    meta_maps=meta_maps,
                )
            )

        # Group by (media_type, normalized_title, production_year), falling back to
        # yearless grouping and merging yearless items into a unique matching year group.
        title_years: dict[tuple[str, str], set[int]] = {}
        for rec in built_items:
            nt = rec["norm_title"]
            yr = rec["prod_year"]
            if nt and yr is not None:
                title_years.setdefault((rec["entry"]["media_type"], nt), set()).add(int(yr))

        groups: dict[tuple[str, str, int | None], list[dict[str, Any]]] = {}
        for rec in built_items:
            entry = rec["entry"]
            mt = entry["media_type"]
            nt = rec["norm_title"]
            yr = int(rec["prod_year"]) if rec["prod_year"] is not None else None
            if not nt:
                gkey: tuple[str, str, int | None] = (mt, f"__folder__:{entry['folder_name']}", yr)
            else:
                known_years = title_years.get((mt, nt), set())
                if yr is None and len(known_years) == 1:
                    yr = next(iter(known_years))
                gkey = (mt, nt, yr)
            groups.setdefault(gkey, []).append(entry)

        results: list[dict[str, Any]] = []
        for rec in built_items:
            entry = rec["entry"]
            mt = entry["media_type"]
            nt = rec["norm_title"]
            yr = int(rec["prod_year"]) if rec["prod_year"] is not None else None
            if not nt:
                gkey = (mt, f"__folder__:{entry['folder_name']}", yr)
            else:
                known_years = title_years.get((mt, nt), set())
                if yr is None and len(known_years) == 1:
                    yr = next(iter(known_years))
                gkey = (mt, nt, yr)

            siblings_all = groups.get(gkey, [entry])
            entry["duplicate_count"] = len(siblings_all)
            entry["duplicate_siblings"] = [
                {
                    "folder_name": s["folder_name"],
                    "size_bytes": s["size_bytes"],
                    "file_count": s["file_count"],
                    "quality_tag": s["quality_tag"],
                }
                for s in siblings_all
                if s["folder_name"] != entry["folder_name"]
            ]

            raw_title = entry.pop("raw_display_title", "")
            if q_lower and (
                q_lower not in raw_title.lower()
                and q_lower not in entry["display_title"].lower()
                and q_lower not in entry["folder_name"].lower()
            ):
                continue

            if rec["warm_spec"]:
                warm_specs.append(rec["warm_spec"])
            results.append(entry)

        if warm_specs:
            self._schedule_poster_warm(warm_specs)
        return results

    @staticmethod
    def _validate_folder_name(name: str, label: str = "folder name") -> str:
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

    async def rename_catalog_folder(
        self,
        *,
        media_type: str,
        old_folder_name: str,
        new_folder_name: str,
    ) -> dict[str, Any]:
        if media_type not in MEDIA_TYPE_MAP:
            raise ValueError(f"Unsupported media_type: {media_type}")
        old_name = self._validate_folder_name(old_folder_name, "old_folder_name")
        new_name = self._validate_folder_name(new_folder_name, "new_folder_name")
        if old_name == new_name:
            raise ValueError("New folder name is the same as the current name")

        subdir = MEDIA_TYPE_MAP[media_type]["remote_subdir"]
        old_remote_path = self._validate_remote_path(
            f"{settings.rclone_remote}/{subdir}/{old_name}", media_type
        )
        new_remote_path = self._validate_remote_path(
            f"{settings.rclone_remote}/{subdir}/{new_name}", media_type
        )

        for rot in self.db.list_rotations(("queued", "importing", "removing")):
            if rot["remote_path"] in (old_remote_path, new_remote_path):
                raise ValueError(f"Cannot rename while rotation job '{rot['folder_name']}' is {rot['status']}")
        for exp in self.db.list_exports(("queued", "exporting")):
            if exp["remote_path"] in (old_remote_path, new_remote_path):
                raise ValueError(f"Cannot rename while export job '{exp['folder_name']}' is {exp['status']}")

        existing_items = await self.rclone.list_category(media_type, force_refresh=True)
        source_entry = next((it for it in existing_items if it["folder_name"] == old_name), None)
        if not source_entry:
            raise ValueError(f"Source Drive folder '{old_name}' not found")
        if any(it["folder_name"] == new_name for it in existing_items):
            raise ValueError(f"A Drive folder named '{new_name}' already exists")

        try:
            await self.rclone.rename_folder(old_remote_path, new_remote_path)
        except Exception as exc:
            self._log("error", "rename", f"Drive rename failed: {old_name}", str(exc))
            raise
        updated_counts = self.db.rename_remote_references(
            old_remote_path=old_remote_path,
            new_remote_path=new_remote_path,
            new_folder_name=new_name,
            old_cache_key=make_cache_key(media_type, old_name),
            new_cache_key=make_cache_key(media_type, new_name),
        )
        await self.rclone.patch_cached_rename(media_type, old_name, new_name, new_remote_path)

        patched_remote = {
            **source_entry,
            "folder_name": new_name,
            "display_title": clean_display_title(new_name),
            "norm_key": normalize_title_key(new_name, strip_year=False),
            "norm_key_noyear": normalize_title_key(new_name, strip_year=True),
            "remote_path": new_remote_path,
        }
        jf_items = await self.jellyfin.get_library_index(force_refresh=False)
        meta_maps, by_local_path, by_remote_path = self._catalog_lookup_context(jf_items)
        rec = self._build_catalog_item_record(
            patched_remote,
            by_local_path=by_local_path,
            by_remote_path=by_remote_path,
            local_entries=self._scan_local_folders(media_type),
            jf_items=jf_items,
            meta_maps=meta_maps,
        )
        updated_entry = rec["entry"]
        updated_entry.pop("raw_display_title", None)
        if rec["warm_spec"]:
            self._schedule_poster_warm([rec["warm_spec"]])

        self._log("info", "rename", f"Renamed Drive folder: {old_name}", f"-> {new_name}")
        return {
            "media_type": media_type,
            "old_folder_name": old_name,
            "new_folder_name": new_name,
            "old_remote_path": old_remote_path,
            "new_remote_path": new_remote_path,
            "updated_rows": updated_counts,
            "item": updated_entry,
        }

    async def delete_catalog_folder(
        self,
        *,
        media_type: str,
        folder_name: str,
    ) -> dict[str, Any]:
        if media_type not in MEDIA_TYPE_MAP:
            raise ValueError(f"Unsupported media_type: {media_type}")
        cleaned_name = self._validate_folder_name(folder_name, "folder_name")
        subdir = MEDIA_TYPE_MAP[media_type]["remote_subdir"]
        remote_path = self._validate_remote_path(
            f"{settings.rclone_remote}/{subdir}/{cleaned_name}",
            media_type,
        )
        self.rclone.validate_remote_child_path(remote_path)

        for rot in self.db.list_rotations(("queued", "importing", "active", "removing")):
            if rot["remote_path"] == remote_path:
                raise ValueError(
                    f"Cannot delete '{cleaned_name}': active rotation '{rot['folder_name']}' ({rot['status']}) points to this remote folder"
                )
        for exp in self.db.list_exports(("queued", "exporting")):
            if exp["remote_path"] == remote_path:
                raise ValueError(
                    f"Cannot delete '{cleaned_name}': export job '{exp['folder_name']}' is currently {exp['status']}"
                )

        existing_items = await self.rclone.list_category(media_type, force_refresh=True)
        target = next((it for it in existing_items if it["folder_name"] == cleaned_name), None)
        if not target:
            raise ValueError(f"Drive folder '{cleaned_name}' not found")

        try:
            await self.rclone.delete_remote_folder(remote_path)
        except Exception as exc:
            self._log("error", "removal", f"Drive delete failed: {cleaned_name}", str(exc))
            raise

        cleaned_rows = self.db.cleanup_purged_remote(
            remote_path=remote_path,
            cache_key=make_cache_key(media_type, cleaned_name),
            delete_inactive_rotations=False,
        )
        await self.rclone.patch_cached_delete(media_type, cleaned_name)
        size_gib = float(target.get("size_bytes", 0)) / (1024 ** 3)
        self._log(
            "warning",
            "removal",
            f"Deleted Drive folder: {cleaned_name}",
            f"{remote_path} ({size_gib:.2f} GiB, {target.get('file_count', 0)} files)",
        )
        return {
            "media_type": media_type,
            "folder_name": cleaned_name,
            "remote_path": remote_path,
            "size_bytes": target.get("size_bytes", 0),
            "file_count": target.get("file_count", 0),
            "cleaned_rows": cleaned_rows,
        }

    async def refresh_item_metadata(
        self,
        *,
        media_type: str,
        folder_name: str,
        title: str | None = None,
        year: int | None = None,
        jf_items: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Purge cached TMDB/poster data for an item and re-fetch fresh metadata."""
        if media_type not in MEDIA_TYPE_MAP:
            raise ValueError(f"Unsupported media_type: {media_type}")
        cleaned_name = self._validate_folder_name(folder_name, "folder_name")
        local_candidate = self._library_subdir(media_type) / cleaned_name
        local_path = local_candidate if local_candidate.is_dir() else None

        # Also clean any leftover opposite-type cache row if no folder exists in that opposite category
        opp_type = "tv" if media_type == "movie" else "movie"
        opp_key = make_cache_key(opp_type, cleaned_name)
        opp_local = self._library_subdir(opp_type) / cleaned_name
        opp_active = any(
            make_cache_key(r["media_type"], r["folder_name"]) == opp_key
            for r in self.db.list_rotations(("queued", "importing", "active", "removing"))
        )
        if not opp_local.is_dir() and not opp_active:
            opp_remote_items = (
                await self.rclone.list_category(opp_type, force_refresh=False)
                if settings.rclone_remote
                else []
            )
            if not any(it["folder_name"] == cleaned_name for it in opp_remote_items):
                self.posters.purge_cache_entry(opp_key)

        remote_items = (
            await self.rclone.list_category(media_type, force_refresh=False)
            if settings.rclone_remote
            else []
        )
        remote_entry = next((it for it in remote_items if it["folder_name"] == cleaned_name), None)
        artwork_rel = remote_entry.get("artwork_rel") if remote_entry else None
        effective_remote = remote_entry["remote_path"] if remote_entry else None

        jf_paths = [f"{self._jellyfin_subdir(media_type)}/{cleaned_name}"]
        prefetched_jf = None
        if jf_items is not None:
            prefetched_jf = self.jellyfin.match_library_item(
                jf_items,
                jellyfin_paths=jf_paths,
                media_type=media_type,
                folder_name=cleaned_name,
            )
        refreshed = await self.posters.refresh_metadata(
            media_type=media_type,
            folder_name=cleaned_name,
            title=title,
            year=year,
            local_path=local_path,
            remote_path=effective_remote,
            jellyfin_paths=jf_paths,
            artwork_rel=artwork_rel,
            jf_item=prefetched_jf,
        )

        cache_key = refreshed["cache_key"]
        cached_file = self.posters.resolve_cached_file(refreshed)
        poster_url: str | None = None
        if cached_file:
            ts = int(time.time() * 1000)
            qs_params: dict[str, str] = {
                "media_type": media_type,
                "folder_name": cleaned_name,
                "t": str(ts),
            }
            if local_path:
                qs_params["local_path"] = str(local_path)
            if effective_remote:
                qs_params["remote_path"] = effective_remote
            if artwork_rel:
                qs_params["artwork_rel"] = artwork_rel
            poster_url = f"/api/posters/{cache_key}?{urlencode(qs_params)}"

        resolved_title = refreshed.get("title") or clean_display_title(cleaned_name)
        self._log(
            "info",
            "jellyfin",
            f"Refreshed metadata: {resolved_title}",
            f"{media_type} · source={refreshed.get('poster_source', 'none')}",
        )
        return {
            "cache_key": cache_key,
            "media_type": media_type,
            "folder_name": cleaned_name,
            "metadata_title": resolved_title,
            "display_title": resolved_title,
            "production_year": refreshed.get("production_year"),
            "overview": refreshed.get("overview"),
            "jellyfin_item_id": refreshed.get("jellyfin_item_id"),
            "poster_url": poster_url,
            "poster_source": refreshed.get("poster_source", "none"),
        }

    async def refresh_all_metadata(self, media_type: str = "all") -> int:
        """Purge and refresh metadata for all library items."""
        types = list(MEDIA_TYPE_MAP) if media_type == "all" else [media_type]
        if any(t not in MEDIA_TYPE_MAP for t in types):
            raise ValueError(f"Unsupported media_type: {media_type}")
        jf_items = await self.jellyfin.get_library_index(force_refresh=True)
        targets: list[tuple[str, str]] = []
        seen_targets: set[tuple[str, str]] = set()
        for mt in types:
            for entry in self._scan_local_folders(mt):
                pair = (mt, entry["name"])
                if pair not in seen_targets:
                    seen_targets.add(pair)
                    targets.append(pair)
            remote_items = (
                await self.rclone.list_category(mt, force_refresh=False)
                if settings.rclone_remote
                else []
            )
            for it in remote_items:
                pair = (mt, it["folder_name"])
                if pair not in seen_targets:
                    seen_targets.add(pair)
                    targets.append(pair)
        count = 0
        for mt, fname in targets:
            try:
                await self.refresh_item_metadata(media_type=mt, folder_name=fname, jf_items=jf_items)
                count += 1
            except Exception as exc:
                logger.warning("Bulk refresh failed for %s/%s: %s", mt, fname, exc)
        self._log(
            "info",
            "jellyfin",
            f"Refreshed all metadata: {count} items",
            f"media_type={media_type}",
        )
        return count

    def _reserved_import_bytes(self, *, exclude_rotation_id: int | None = None) -> int:
        """Compute remaining uncommitted bytes across queued and in-flight imports."""
        reserved = 0
        for row in self.db.list_rotations(("queued", "importing")):
            if exclude_rotation_id is not None and int(row["id"]) == exclude_rotation_id:
                continue
            expected = int(row.get("size_bytes") or 0)
            transferred = 0
            raw_prog = row.get("progress_json")
            if raw_prog:
                try:
                    prog = json.loads(raw_prog) if isinstance(raw_prog, str) else raw_prog
                    if isinstance(prog, dict):
                        transferred = max(0, int(prog.get("bytes_transferred") or 0))
                        if expected <= 0:
                            expected = max(0, int(prog.get("total_bytes") or 0))
                except (ValueError, TypeError):
                    pass
            reserved += max(0, expected - transferred)
        return reserved

    def _check_import_disk_space(
        self,
        folder_name: str,
        expected_total: int,
        *,
        exclude_rotation_id: int | None = None,
    ) -> None:
        min_free_bytes = int(max(0.0, settings.min_free_disk_gib) * (1024 ** 3))
        if min_free_bytes <= 0:
            return
        free_bytes = self._get_free_disk_bytes()
        reserved_bytes = self._reserved_import_bytes(exclude_rotation_id=exclude_rotation_id)
        available_bytes = max(0, free_bytes - reserved_bytes)
        remaining_after = available_bytes - expected_total
        if remaining_after < min_free_bytes:
            shortfall = min_free_bytes - remaining_after
            reserved_note = (
                f" ({reserved_bytes / (1024 ** 3):.1f} GiB reserved by queued/importing jobs)"
                if reserved_bytes > 0
                else ""
            )
            raise ValueError(
                f"Insufficient disk space for '{folder_name}' "
                f"({expected_total / (1024 ** 3):.1f} GiB): "
                f"{available_bytes / (1024 ** 3):.1f} GiB available{reserved_note} would drop to "
                f"{max(0, remaining_after) / (1024 ** 3):.1f} GiB, below the "
                f"{settings.min_free_disk_gib:g} GiB minimum "
                f"({shortfall / (1024 ** 3):.1f} GiB more free space needed)"
            )

    async def start_import(
        self,
        *,
        remote_path: str,
        media_type: str,
        title: str | None = None,
        ttl_days: int | None = None,
        expires_at: str | None = None,
        pinned: bool = False,
    ) -> dict[str, Any]:
        cleaned_remote = self._validate_remote_path(remote_path, media_type)
        folder_name = cleaned_remote.rsplit("/", 1)[-1]
        local_path = self._library_subdir(media_type) / folder_name
        self._assert_safe_library_child(local_path, media_type)

        if self.db.get_active_by_local_path(str(local_path)):
            raise ValueError(f"'{folder_name}' is already in active rotation or importing")
        if local_path.exists():
            raise ValueError(
                f"Local folder '{local_path}' already exists. Use 'Adopt into Rotation' instead of overwriting."
            )

        remote_files = await self.rclone.list_remote_files(cleaned_remote)
        if not remote_files:
            raise ValueError(f"No media files found in remote folder '{cleaned_remote}'")

        has_remote_video = any(
            Path(str(f.get("Name", ""))).suffix.lower() in VIDEO_EXTENSIONS
            for f in remote_files
        )
        expected_total = sum(int(f.get("Size", 0) or 0) for f in remote_files)
        self._check_import_disk_space(folder_name, expected_total)

        initial_progress = {
            "bytes_transferred": 0,
            "total_bytes": expected_total,
            "percent": 0.0,
            "speed_bps": 0.0,
            "eta_seconds": None,
            "transfers": 0,
            "total_transfers": len(remote_files),
        }
        resolved_expires = compute_expires_at(ttl_days=ttl_days, expires_at=expires_at, pinned=pinned)
        jellyfin_path = f"{self._jellyfin_subdir(media_type)}/{folder_name}"
        row = self.db.create_rotation(
            media_type=media_type,
            title=(title or clean_display_title(folder_name)).strip(),
            folder_name=folder_name,
            remote_path=cleaned_remote,
            local_path=str(local_path),
            jellyfin_path=jellyfin_path,
            expires_at=resolved_expires,
            pinned=pinned,
            status="queued",
            size_bytes=expected_total,
            progress_text="Queued (waiting for transfer slot)...",
            progress_json=json.dumps(initial_progress),
        )

        rot_key = f"rotation:{row['id']}"
        self.rclone.clear_cancelled(rot_key)
        self._log(
            "info",
            "import",
            f"Queued import: {row['title']}",
            f"{cleaned_remote} ({expected_total / (1024 ** 3):.2f} GiB)",
        )
        self._spawn(
            self._run_import_task(row["id"], cleaned_remote, local_path, expect_video=has_remote_video),
            job_key=rot_key,
        )
        return self.enrich_rotation(row)

    async def _cleanup_partial_import(self, local_path: Path, media_type: str) -> None:
        try:
            resolved = self._assert_safe_library_child(local_path, media_type)
            if resolved.exists():
                await asyncio.to_thread(shutil.rmtree, resolved)
        except Exception as exc:
            logger.warning("Failed partial local cleanup for %s: %s", local_path, exc)

    async def _run_import_task(
        self,
        rotation_id: int,
        remote_path: str,
        local_path: Path,
        *,
        expect_video: bool = True,
    ) -> None:
        rot_key = f"rotation:{rotation_id}"
        progress_cb = self._make_progress_cb(self.db.update_rotation, rotation_id)
        row = self.db.get_rotation(rotation_id)
        media_type = row["media_type"] if row else ("tv" if "/Shows/" in remote_path else "movie")

        def _mark_started() -> None:
            self.db.update_rotation(
                rotation_id,
                status="importing",
                progress_text="Starting rclone copy...",
                last_error=None,
            )

        try:
            await self.rclone.copy_folder(
                remote_path,
                local_path,
                progress_cb=progress_cb,
                job_id=rot_key,
                on_started=_mark_started,
            )
            if self.rclone.is_cancelled(rot_key):
                raise JobCancelledError("Cancelled by user")
            inspection = await asyncio.to_thread(inspect_local_folder, local_path)
            size_bytes = inspection["total_bytes"]
            if expect_video and inspection["video_count"] == 0:
                err_msg = "rclone copy finished, but no video file was found on disk"
                self.db.update_rotation(
                    rotation_id,
                    status="failed",
                    size_bytes=size_bytes,
                    progress_text="Failed",
                    progress_json=None,
                    last_error=err_msg,
                )
                title = (row["title"] if row else clean_display_title(local_path.name))
                self._notify(
                    f"Import Failed: {title}",
                    f"{title}: {err_msg}",
                    priority="high",
                )
                self._log("error", "import", f"Import failed: {title}", err_msg)
                return

            progress_label = (
                "Verified locally" if inspection["verified_local"] else "Completed (no video file)"
            )
            self.db.update_rotation(
                rotation_id,
                status="active",
                size_bytes=size_bytes,
                progress_text=progress_label,
                progress_json=None,
                last_error=None,
            )
            title = (row["title"] if row else clean_display_title(local_path.name))
            size_gib = size_bytes / (1024 ** 3)
            rot_note = "Pinned (no auto-expiry)" if (row and row.get("pinned")) else f"Kept in rotation ({progress_label})"
            self._notify(
                f"Import Completed: {title}",
                f"{title} ({size_gib:.2f} GiB) imported to local library. Post-action: {rot_note}.",
            )
            self._log("success", "import", f"Import completed: {title}", f"{size_gib:.2f} GiB · {rot_note}")
            await self.jellyfin.refresh_library()
            await self.sync_leaving_soon()
            # Re-sync shortly after so newly scanned Jellyfin items are picked up into Leaving Soon.
            self._spawn(self._delayed_leaving_soon_sync(25))
        except (JobCancelledError, asyncio.CancelledError):
            logger.info("Import cancelled for rotation %s (%s)", rotation_id, remote_path)
            await self._cleanup_partial_import(local_path, media_type)
            self.db.update_rotation(
                rotation_id,
                status="cancelled",
                progress_text="Cancelled",
                progress_json=None,
                last_error=None,
            )
            title = (row["title"] if row else clean_display_title(local_path.name))
            self._log("warning", "import", f"Import cancelled: {title}", remote_path)
        except Exception as exc:
            logger.exception("Import failed for rotation %s (%s)", rotation_id, remote_path)
            self.db.update_rotation(
                rotation_id,
                status="failed",
                progress_text="Failed",
                last_error=str(exc),
            )
            title = (row["title"] if row else clean_display_title(local_path.name))
            self._notify(
                f"Import Failed: {title}",
                f"{title}: {str(exc)[:300]}",
                priority="high",
            )
            self._log("error", "import", f"Import failed: {title}", str(exc))

    async def _delayed_leaving_soon_sync(self, delay_seconds: int) -> None:
        await asyncio.sleep(delay_seconds)
        await self.sync_leaving_soon()
        jf_items = await self.jellyfin.get_library_index(force_refresh=True)
        for row in self.db.list_rotations(("active",)):
            await self.posters.ensure_cached(
                media_type=row["media_type"],
                folder_name=row["folder_name"],
                local_path=Path(row["local_path"]) if row.get("local_path") else None,
                remote_path=row.get("remote_path"),
                jellyfin_paths=[row["jellyfin_path"]] if row.get("jellyfin_path") else [],
                jf_item=self.jellyfin.match_library_item(
                    jf_items,
                    jellyfin_paths=[row["jellyfin_path"]] if row.get("jellyfin_path") else [],
                    media_type=row["media_type"],
                    folder_name=row["folder_name"],
                ),
            )

    async def adopt_existing(
        self,
        *,
        remote_path: str,
        media_type: str,
        local_folder_name: str,
        title: str | None = None,
        ttl_days: int | None = None,
        expires_at: str | None = None,
        pinned: bool = False,
    ) -> dict[str, Any]:
        cleaned_remote = self._validate_remote_path(remote_path, media_type)
        if "/" in local_folder_name or local_folder_name in {"", ".", ".."}:
            raise ValueError("Invalid local_folder_name")
        local_path = self._library_subdir(media_type) / local_folder_name
        self._assert_safe_library_child(local_path, media_type)

        if not local_path.is_dir():
            raise ValueError(f"Local folder '{local_path}' does not exist")
        if self.db.get_active_by_local_path(str(local_path)):
            raise ValueError(f"'{local_folder_name}' is already managed by Drivearr")

        ok, msg = await self.rclone.verify_local_backed_up_on_remote(local_path, cleaned_remote)
        if not ok:
            raise ValueError(f"Cannot adopt: {msg}")

        size_bytes = await asyncio.to_thread(compute_dir_size, local_path)
        resolved_expires = compute_expires_at(ttl_days=ttl_days, expires_at=expires_at, pinned=pinned)
        jellyfin_path = f"{self._jellyfin_subdir(media_type)}/{local_folder_name}"

        row = self.db.create_rotation(
            media_type=media_type,
            title=(title or clean_display_title(local_folder_name)).strip(),
            folder_name=local_folder_name,
            remote_path=cleaned_remote,
            local_path=str(local_path),
            jellyfin_path=jellyfin_path,
            expires_at=resolved_expires,
            pinned=pinned,
            status="active",
            size_bytes=size_bytes,
            adopted=True,
            progress_text="Adopted local folder",
        )
        await self.sync_leaving_soon()
        return self.enrich_rotation(self.db.get_rotation(row["id"]) or row)

    async def extend_rotation(
        self,
        rotation_id: int,
        *,
        days: int | None = None,
        expires_at: str | None = None,
    ) -> dict[str, Any]:
        row = self.db.get_rotation(rotation_id)
        if not row or row["status"] != "active":
            raise ValueError("Active rotation item not found")

        if expires_at:
            new_expires = compute_expires_at(expires_at=expires_at)
        elif days is not None:
            if days < 1 or days > 3650:
                raise ValueError("days must be between 1 and 3650")
            now = datetime.now(timezone.utc)
            current_exp = _parse_iso(row.get("expires_at"))
            base = current_exp if (current_exp and current_exp > now) else now
            new_expires = (base + timedelta(days=days)).isoformat()
        else:
            raise ValueError("Provide either days or expires_at")

        new_exp_dt = _parse_iso(new_expires)
        reset_24h = 0 if (new_exp_dt and (new_exp_dt - datetime.now(timezone.utc)).total_seconds() > 86400) else int(row.get("notified_24h") or 0)
        updated = self.db.update_rotation(
            rotation_id,
            expires_at=new_expires,
            notified_24h=reset_24h,
            last_error=None,
        )
        await self.sync_leaving_soon()
        self._log("info", "expiry", f"Extended expiry: {row['title']}", new_expires)
        jf_items = await self.jellyfin.get_library_index()
        return self.enrich_rotation(
            self.db.get_rotation(rotation_id) or updated or row,
            jf_items=jf_items,
            meta_maps=self._metadata_lookup_maps(),
        )

    async def set_expiry(
        self,
        rotation_id: int,
        *,
        days_left: float | None = None,
        expires_at: str | None = None,
    ) -> dict[str, Any]:
        row = self.db.get_rotation(rotation_id)
        if not row or row["status"] != "active":
            raise ValueError("Active rotation item not found")

        now = datetime.now(timezone.utc)
        if days_left is not None:
            if not math.isfinite(days_left) or days_left <= 0 or days_left > 3650:
                raise ValueError("days_left must be greater than 0 and at most 3650")
            target_dt = now + timedelta(days=days_left)
        elif expires_at is not None and expires_at.strip():
            raw = expires_at.strip()
            tz = ZoneInfo(settings.timezone)
            if len(raw) == 10:
                target_dt = (
                    datetime.strptime(raw, "%Y-%m-%d")
                    .replace(hour=23, minute=59, second=59, tzinfo=tz)
                    .astimezone(timezone.utc)
                )
            else:
                try:
                    parsed = datetime.fromisoformat(raw)
                except ValueError as exc:
                    raise ValueError("Invalid expires_at datetime format") from exc
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=tz)
                target_dt = parsed.astimezone(timezone.utc)
            if target_dt <= now:
                raise ValueError("Expiration time must be in the future")
        else:
            raise ValueError("Provide either days_left or expires_at")

        reset_24h = 0 if (target_dt - now).total_seconds() > 86400 else int(row.get("notified_24h") or 0)
        updated = self.db.update_rotation(
            rotation_id,
            expires_at=target_dt.isoformat(),
            pinned=0,
            notified_24h=reset_24h,
            last_error=None,
        )
        await self.sync_leaving_soon()
        self._log("info", "expiry", f"Updated expiry: {row['title']}", target_dt.isoformat())
        jf_items = await self.jellyfin.get_library_index()
        return self.enrich_rotation(
            self.db.get_rotation(rotation_id) or updated or row,
            jf_items=jf_items,
            meta_maps=self._metadata_lookup_maps(),
        )

    async def set_pinned(self, rotation_id: int, pinned: bool) -> dict[str, Any]:
        row = self.db.get_rotation(rotation_id)
        if not row or row["status"] != "active":
            raise ValueError("Active rotation item not found")

        updates: dict[str, Any] = {"pinned": 1 if pinned else 0, "last_error": None}
        if not pinned and not row.get("expires_at"):
            updates["expires_at"] = compute_expires_at(ttl_days=30)

        updated = self.db.update_rotation(rotation_id, **updates)
        await self.sync_leaving_soon()
        self._log("info", "expiry", f"{'Pinned' if pinned else 'Unpinned'}: {row['title']}", row["local_path"])
        return self.enrich_rotation(self.db.get_rotation(rotation_id) or updated or row)

    async def remove_rotation(self, rotation_id: int, *, is_auto: bool = False) -> dict[str, Any]:
        row = self.db.get_rotation(rotation_id)
        if not row:
            raise ValueError("Rotation item not found")
        if row["status"] != "active":
            raise ValueError(f"Item is currently '{row['status']}' and cannot be removed")
        if is_auto and row["pinned"]:
            raise ValueError("Refusing auto-removal of pinned item")

        local_path = Path(row["local_path"])
        resolved = self._assert_safe_library_child(local_path, row["media_type"])
        self.db.update_rotation(rotation_id, status="removing", progress_text="Verifying remote files...")

        try:
            if resolved.exists():
                ok, verify_msg = await self.rclone.verify_local_backed_up_on_remote(resolved, row["remote_path"])
                if not ok:
                    self.db.update_rotation(
                        rotation_id,
                        status="active",
                        progress_text="",
                        last_error=f"Safety check blocked deletion: {verify_msg}",
                    )
                    raise RuntimeError(f"Safety check blocked deletion: {verify_msg}")

                await self.posters.snapshot_before_delete(
                    media_type=row["media_type"],
                    folder_name=row["folder_name"],
                    local_path=resolved,
                    remote_path=row["remote_path"],
                    jellyfin_path=row["jellyfin_path"],
                )
                self.db.update_rotation(rotation_id, progress_text="Deleting local folder...")
                await asyncio.to_thread(shutil.rmtree, resolved)
            else:
                # Even if folder was already gone locally, confirm remote exists before marking removed.
                remote_files = await self.rclone.list_remote_files(row["remote_path"])
                if not remote_files:
                    raise RuntimeError(f"No remote files found at {row['remote_path']}")

            now_iso = datetime.now(timezone.utc).isoformat()
            updated = self.db.update_rotation(
                rotation_id,
                status="removed",
                removed_at=now_iso,
                progress_text="Removed",
                last_error=None,
            )
            await self.sync_leaving_soon()
            await self.jellyfin.refresh_library()
            freed_gib = (row.get("size_bytes") or 0) / (1024 ** 3)
            self._log(
                "success",
                "removal",
                f"{'Auto-removed' if is_auto else 'Removed'} local copy: {row['title']}",
                f"Freed {freed_gib:.2f} GiB · {row['local_path']}",
            )
            return self.enrich_rotation(updated or row)
        except Exception as exc:
            self._log("error", "removal", f"Removal failed: {row['title']}", str(exc))
            if self.db.get_rotation(rotation_id) and self.db.get_rotation(rotation_id)["status"] == "removing":  # type: ignore[index]
                self.db.update_rotation(
                    rotation_id,
                    status="active",
                    progress_text="",
                    last_error=str(exc),
                )
            raise

    def _resolve_job(
        self,
        job_id: str,
        kind: str | None = None,
        *,
        preferred_statuses: tuple[str, ...] = (),
    ) -> tuple[str, dict[str, Any]]:
        raw = job_id.strip()
        parsed_kind = kind
        if ":" in raw:
            prefix, tail = raw.split(":", 1)
            if prefix not in {"rotation", "export"} or not tail.isdigit():
                raise ValueError(f"Invalid job_id '{job_id}'")
            parsed_kind = prefix
            num_id = int(tail)
        elif raw.isdigit():
            num_id = int(raw)
        else:
            raise ValueError(f"Invalid job_id '{job_id}'")

        if parsed_kind == "rotation":
            row = self.db.get_rotation(num_id)
            if not row:
                raise ValueError("Rotation job not found")
            return "rotation", row
        if parsed_kind == "export":
            row = self.db.get_export(num_id)
            if not row:
                raise ValueError("Export job not found")
            return "export", row

        rot_row = self.db.get_rotation(num_id)
        exp_row = self.db.get_export(num_id)
        if preferred_statuses:
            rot_match = rot_row and rot_row.get("status") in preferred_statuses
            exp_match = exp_row and exp_row.get("status") in preferred_statuses
            if rot_match and not exp_match:
                return "rotation", rot_row  # type: ignore[return-value]
            if exp_match and not rot_match:
                return "export", exp_row  # type: ignore[return-value]
        if rot_row:
            return "rotation", rot_row
        if exp_row:
            return "export", exp_row
        raise ValueError("Job not found")

    async def cancel_job(self, job_id: str, kind: str | None = None) -> dict[str, Any]:
        resolved_kind, row = self._resolve_job(
            job_id,
            kind,
            preferred_statuses=("queued", "importing", "exporting"),
        )
        num_id = int(row["id"])
        job_key = f"{resolved_kind}:{num_id}"
        allowed = ("queued", "importing") if resolved_kind == "rotation" else ("queued", "exporting")
        if row["status"] not in allowed:
            raise ValueError(f"Job is '{row['status']}' and cannot be cancelled")

        had_proc = await self.rclone.terminate_job_process(job_key)
        task = self._job_tasks.get(job_key)
        if task and not task.done():
            if not had_proc:
                task.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=5.0)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass

        if resolved_kind == "rotation":
            latest = self.db.get_rotation(num_id)
            if latest and latest["status"] in ("queued", "importing"):
                await self._cleanup_partial_import(Path(latest["local_path"]), latest["media_type"])
                latest = self.db.update_rotation(
                    num_id,
                    status="cancelled",
                    progress_text="Cancelled",
                    progress_json=None,
                    last_error=None,
                )
            item = self.enrich_rotation(latest or row)
        else:
            latest = self.db.get_export(num_id)
            if latest and latest["status"] in ("queued", "exporting"):
                latest = self.db.update_export(
                    num_id,
                    status="cancelled",
                    verified_remote=0,
                    progress_text="Cancelled",
                    progress_json=None,
                    last_error=None,
                )
            item = self.enrich_export(latest or row)

        return {"kind": resolved_kind, "job_id": job_key, "item": item}

    async def retry_job(self, job_id: str, kind: str | None = None) -> dict[str, Any]:
        resolved_kind, row = self._resolve_job(
            job_id,
            kind,
            preferred_statuses=("failed", "cancelled"),
        )
        num_id = int(row["id"])
        job_key = f"{resolved_kind}:{num_id}"
        if row["status"] not in ("failed", "cancelled"):
            raise ValueError(f"Only failed or cancelled jobs can be retried (current: '{row['status']}')")

        if resolved_kind == "rotation":
            local_path = Path(row["local_path"])
            media_type = row["media_type"]
            self._assert_safe_library_child(local_path, media_type)
            if self.db.get_active_by_local_path(str(local_path)):
                raise ValueError(f"'{row['folder_name']}' is already in active rotation or queued")

            remote_files = await self.rclone.list_remote_files(row["remote_path"])
            if not remote_files:
                raise ValueError(f"No media files found in remote folder '{row['remote_path']}'")

            has_remote_video = any(
                Path(str(f.get("Name", ""))).suffix.lower() in VIDEO_EXTENSIONS
                for f in remote_files
            )
            expected_total = sum(int(f.get("Size", 0) or 0) for f in remote_files)
            self._check_import_disk_space(
                row["folder_name"],
                expected_total,
                exclude_rotation_id=num_id,
            )

            initial_progress = {
                "bytes_transferred": 0,
                "total_bytes": expected_total,
                "percent": 0.0,
                "speed_bps": 0.0,
                "eta_seconds": None,
                "transfers": 0,
                "total_transfers": len(remote_files),
            }
            updated = self.db.update_rotation(
                num_id,
                status="queued",
                size_bytes=expected_total,
                progress_text="Queued (waiting for transfer slot)...",
                progress_json=json.dumps(initial_progress),
                last_error=None,
            )
            self.rclone.clear_cancelled(job_key)
            self._spawn(
                self._run_import_task(
                    num_id,
                    row["remote_path"],
                    local_path,
                    expect_video=has_remote_video,
                ),
                job_key=job_key,
            )
            return {"kind": "rotation", "job_id": job_key, "item": self.enrich_rotation(updated or row)}

        local_path = Path(row["local_path"])
        media_type = row["media_type"]
        resolved_local = self._assert_safe_library_child(local_path, media_type)
        if not resolved_local.is_dir():
            raise ValueError(f"Local folder '{resolved_local}' no longer exists")
        if self.db.get_active_export_by_local_path(str(resolved_local)):
            raise ValueError(f"'{row['folder_name']}' already has a queued or active export")
        active_rot = self.db.get_active_by_local_path(str(resolved_local))
        if active_rot and active_rot["status"] in {"queued", "importing", "removing"}:
            raise ValueError(f"'{row['folder_name']}' is currently '{active_rot['status']}'")

        summary = await asyncio.to_thread(inspect_local_folder, resolved_local)
        if summary["total_files"] <= 0:
            raise ValueError(f"No exportable files found in '{row['folder_name']}'")

        initial_progress = {
            "bytes_transferred": 0,
            "total_bytes": summary["total_bytes"],
            "percent": 0.0,
            "speed_bps": 0.0,
            "eta_seconds": None,
            "transfers": 0,
            "total_transfers": summary["total_files"],
        }
        updated_exp = self.db.update_export(
            num_id,
            status="queued",
            verified_remote=0,
            size_bytes=summary["total_bytes"],
            progress_text="Queued (waiting for transfer slot)...",
            progress_json=json.dumps(initial_progress),
            completed_at=None,
            last_error=None,
        )
        self.rclone.clear_cancelled(job_key)
        self._spawn(
            self._run_export_task(
                export_id=num_id,
                media_type=media_type,
                local_path=resolved_local,
                remote_path=row["remote_path"],
                post_action=row["post_action"],
                expires_at=row.get("expires_at"),
                pinned=bool(row.get("pinned")),
                replace_remote_folder=row.get("replace_remote_folder"),
            ),
            job_key=job_key,
        )
        return {"kind": "export", "job_id": job_key, "item": self.enrich_export(updated_exp or row)}

    async def unmanage_rotation(self, rotation_id: int) -> dict[str, Any]:
        """Stop rotating an active item while keeping local and remote files untouched."""
        row = self.db.get_rotation(rotation_id)
        if not row:
            raise ValueError("Rotation item not found")
        if row["status"] != "active":
            raise ValueError(f"Item is currently '{row['status']}' and cannot be unmanaged")

        enriched = self.enrich_rotation(row)
        enriched["status"] = "unmanaged"
        self.db.delete_rotation(rotation_id)
        sync_result = await self.sync_leaving_soon()
        self._log("info", "unmanage", f"Unmanaged: {row['title']}", f"Kept local files at {row['local_path']}")
        return {
            "item": enriched,
            "unmanaged": rotation_id,
            "leaving_soon_sync": sync_result,
        }

    async def sync_leaving_soon(self) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        cutoff = now + timedelta(days=settings.leaving_soon_days)
        active_rows = self.db.list_rotations(("active",))

        desired_paths: list[str] = []
        path_to_row_id: dict[str, int] = {}
        for row in active_rows:
            if row["pinned"]:
                continue
            exp = _parse_iso(row.get("expires_at"))
            if exp is None:
                continue
            if exp <= cutoff:
                desired_paths.append(row["jellyfin_path"])
                path_to_row_id[row["jellyfin_path"]] = row["id"]

        result = await self.jellyfin.sync_leaving_soon(settings.leaving_soon_collection, desired_paths)
        if result.get("synced"):
            for jf_path, item_id in result.get("matched_paths", {}).items():
                rid = path_to_row_id.get(jf_path)
                if rid:
                    self.db.update_rotation(rid, jellyfin_item_id=item_id)
        self._last_sync_result = result
        if result.get("synced") and (result.get("added") or result.get("removed")):
            self._log(
                "info",
                "jellyfin",
                "Updated Leaving Soon collection",
                f"+{result.get('added', 0)} / -{result.get('removed', 0)} ({result.get('members', 0)} total)",
            )
        elif not result.get("synced") and result.get("reason") != "JELLYFIN_API_KEY not configured":
            self._log(
                "warning",
                "jellyfin",
                "Leaving Soon sync error",
                str(result.get("reason") or "Unknown error"),
            )
        return result

    async def shorten_watched_rotations(
        self,
        jf_items: list[dict[str, Any]] | None = None,
    ) -> list[int]:
        """Shorten expiry on unpinned watched items when WATCHED_AUTO_SHORTEN_DAYS > 0."""
        shorten_days = settings.watched_auto_shorten_days
        if shorten_days <= 0:
            return []

        items = jf_items if jf_items is not None else await self.jellyfin.get_library_index(force_refresh=True)
        if not items:
            return []

        target_dt = datetime.now(timezone.utc) + timedelta(days=shorten_days)
        shortened_ids: list[int] = []
        for row in self.db.list_rotations(("active",)):
            if row["pinned"]:
                continue
            jf_item = self.jellyfin.match_library_item(
                items,
                jellyfin_paths=[row["jellyfin_path"]] if row.get("jellyfin_path") else [],
                media_type=row["media_type"],
                title_hint=row["title"],
                folder_name=row["folder_name"],
            )
            if not jf_item or not (jf_item.get("UserData") or {}).get("Played"):
                continue
            cur_exp = _parse_iso(row.get("expires_at"))
            if cur_exp is None or cur_exp > target_dt:
                self.db.update_rotation(row["id"], expires_at=target_dt.isoformat())
                shortened_ids.append(row["id"])
                logger.info(
                    "Auto-shortened watched item %s (%s) to %dd remaining",
                    row["id"],
                    row["title"],
                    shorten_days,
                )
        return shortened_ids

    @staticmethod
    def _get_free_disk_bytes() -> int:
        target = settings.local_library_root if settings.local_library_root.exists() else Path("/")
        return shutil.disk_usage(target).free

    async def evict_for_low_disk(self) -> tuple[list[int], list[dict[str, Any]]]:
        """Evict oldest unpinned, Drive-verified rotations while free space is below min_free_disk_gib."""
        if not settings.auto_evict_on_low_disk or settings.min_free_disk_gib <= 0:
            return [], []

        min_free_bytes = int(settings.min_free_disk_gib * (1024 ** 3))
        if self._get_free_disk_bytes() >= min_free_bytes:
            return [], []

        candidates = sorted(
            self.db.list_rotations(("active",)),
            key=lambda r: (r.get("imported_at") or "", r["id"]),
        )
        evicted: list[int] = []
        errors: list[dict[str, Any]] = []
        for row in candidates:
            if self._get_free_disk_bytes() >= min_free_bytes:
                break
            if row["pinned"] or not row.get("remote_path"):
                continue
            rid = row["id"]
            try:
                await self.remove_rotation(rid, is_auto=True)
                evicted.append(rid)
                logger.info(
                    "Low-disk auto-evicted rotation %s (%s) to reclaim space below %.1f GiB threshold",
                    rid,
                    row["title"],
                    settings.min_free_disk_gib,
                )
            except Exception as exc:
                logger.warning("Low-disk eviction skipped for rotation %s: %s", rid, exc)
                errors.append({"id": rid, "error": str(exc)})
        return evicted, errors

    def _notify(self, title: str, message: str, priority: str = "default") -> None:
        self._spawn(send_notification(title, message, priority=priority))

    async def run_expiry_cycle(self) -> dict[str, Any]:
        async with self._expiry_lock:
            watched_shortened = await self.shorten_watched_rotations()
            now = datetime.now(timezone.utc)
            active_rows = self.db.list_rotations(("active",))
            expired_ids: list[int] = []
            removed: list[int] = []
            errors: list[dict[str, Any]] = []
            warned_24h: list[int] = []

            for row in active_rows:
                if row["pinned"]:
                    continue
                exp = _parse_iso(row.get("expires_at"))
                if exp is None:
                    continue
                remaining_sec = (exp - now).total_seconds()
                if remaining_sec <= 0:
                    expired_ids.append(row["id"])
                elif remaining_sec <= 86400 and not row.get("notified_24h"):
                    self.db.update_rotation(row["id"], notified_24h=1)
                    warned_24h.append(row["id"])
                    hours_left = max(1, round(remaining_sec / 3600))
                    local_exp = exp.astimezone(ZoneInfo(settings.timezone)).strftime("%Y-%m-%d %H:%M %Z")
                    self._notify(
                        f"Expiring Soon (<24h): {row['title']}",
                        f"'{row['title']}' expires in ~{hours_left}h ({local_exp}).",
                    )

            for rid in expired_ids:
                row_before = self.db.get_rotation(rid)
                try:
                    removed_item = await self.remove_rotation(rid, is_auto=True)
                    removed.append(rid)
                    freed_gib = (removed_item.get("size_bytes") or (row_before or {}).get("size_bytes") or 0) / (1024 ** 3)
                    title = removed_item.get("title") or (row_before or {}).get("title") or f"Rotation #{rid}"
                    self._notify(
                        f"Auto-Deleted: {title}",
                        f"Removed expired '{title}' from local library (remote verified on Drive). Freed {freed_gib:.2f} GiB.",
                    )
                except Exception as exc:
                    logger.error("Auto-expiry skipped/failed for rotation %s: %s", rid, exc)
                    errors.append({"id": rid, "error": str(exc)})

            low_disk_evicted, evict_errors = await self.evict_for_low_disk()
            for ev_id in low_disk_evicted:
                ev_row = self.db.get_rotation(ev_id)
                if ev_row:
                    freed_gib = (ev_row.get("size_bytes") or 0) / (1024 ** 3)
                    self._notify(
                        f"Low-Disk Auto-Evicted: {ev_row['title']}",
                        f"Evicted '{ev_row['title']}' to maintain free disk reserve. Freed {freed_gib:.2f} GiB.",
                        priority="high",
                    )
            errors.extend(evict_errors)
            sync_res = await self.sync_leaving_soon()
            self.db.prune_activity_log()
            return {
                "checked": len(active_rows),
                "watched_shortened": watched_shortened,
                "warned_24h": warned_24h,
                "expired_found": len(expired_ids),
                "removed": removed,
                "low_disk_evicted": low_disk_evicted,
                "errors": errors,
                "leaving_soon_sync": sync_res,
            }
