from __future__ import annotations

import asyncio
import configparser
import hashlib
import inspect
import json
import os
import re
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Awaitable, Callable

from .config import MEDIA_TYPE_MAP, settings
from .db import Database

IGNORED_REMOTE_FILES = {".ds_store", "._.ds_store", "thumbs.db", "desktop.ini"}
EXPORT_SIDECAR_DIRS = {"extrafanart", "extrathumbs"}
EXPORT_EXCLUDES: tuple[str, ...] = (
    "*.partial",
    "*.part",
    "*.tmp",
    "*.nfo",
    "*.trickplay",
    "*.trickplay/**",
    "extrafanart/**",
    "extrathumbs/**",
)
VIDEO_EXTENSIONS = {".mkv", ".mp4", ".avi", ".mov", ".m4v", ".ts", ".webm", ".iso"}
SUBTITLE_EXTENSIONS = {".srt", ".ass", ".ssa", ".sub", ".idx", ".vtt"}
ARTWORK_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
POSTER_FILENAMES_PRIORITY = (
    "poster.jpg",
    "poster.jpeg",
    "poster.png",
    "poster.webp",
    "folder.jpg",
    "folder.jpeg",
    "folder.png",
    "folder.webp",
)
_LSD_LINE_RE = re.compile(r"^\s*-?\d+\s+\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\s+-?\d+\s+(.+?)\s*$")
_RCLONE_LOG_PREFIX_RE = re.compile(r"^\d{4}/\d{2}/\d{2}\s+\d{2}:\d{2}:\d{2}\s+(?:ERROR|NOTICE|CRITICAL|WARNING)\s*:\s*")

RCLONE_PROVIDER_MAP: dict[str, tuple[str, str]] = {
    "drive": ("Google Drive", "GDrive"),
    "onedrive": ("OneDrive", "OneDrive"),
    "s3": ("S3", "S3"),
    "b2": ("Backblaze B2", "B2"),
    "dropbox": ("Dropbox", "Dropbox"),
    "box": ("Box", "Box"),
    "pcloud": ("pCloud", "pCloud"),
    "mega": ("MEGA", "MEGA"),
    "sftp": ("SFTP", "SFTP"),
    "smb": ("SMB", "SMB"),
    "webdav": ("WebDAV", "WebDAV"),
}
DEFAULT_REMOTE_PROVIDER: tuple[str, str] = ("Cloud", "Cloud")


def is_ignored_filename(name: str) -> bool:
    lower = name.lower()
    return (
        not name
        or lower in IGNORED_REMOTE_FILES
        or name.startswith("._")
        or lower.endswith((".partial", ".part", ".tmp"))
    )


def is_ignored_export_relpath(rel_path: str) -> bool:
    """Return True for OS junk, temp files, and transient Jellyfin sidecars excluded from export parity checks."""
    normalized = rel_path.replace("\\", "/").strip("/")
    if not normalized:
        return True
    parts = normalized.split("/")
    fname = parts[-1]
    if is_ignored_filename(fname):
        return True
    lower_name = fname.lower()
    if lower_name.endswith((".nfo", ".trickplay")):
        return True
    for part in parts[:-1]:
        lower_part = part.lower()
        if lower_part in EXPORT_SIDECAR_DIRS or lower_part.endswith(".trickplay"):
            return True
    return False

_BRACKET_RE = re.compile(r"\[[^\]]*\]")
_RELEASE_TOKENS_RE = re.compile(
    r"\b(?:1080p|720p|2160p|4k|uhd|bluray|blu-ray|bdrip|brrip|webrip|web-dl|webdl|web|"
    r"hdtv|x264|x265|h\.?264|h\.?265|hevc|10bit|8bit|aac|ac3|eac3|ddp5\.?1|dd5\.?1|"
    r"5\.1|7\.1|2\.0|atmos|hybrid|complete|repack|proper|extended|remastered|yts|yify|"
    r"galaxytv|tgx|flux|kontrast|silence|dsnp|amzn|nf|hmax)\b",
    re.IGNORECASE,
)
_YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")
_SEASON_RANGE_RE = re.compile(r"\bS\d{1,2}(?:-S?\d{1,2})?\b|\bSeason\s*\d+(?:-\d+)?\b", re.IGNORECASE)
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def clean_display_title(folder_name: str) -> str:
    """Produce a readable display title from a release/folder name."""
    text = _BRACKET_RE.sub(" ", folder_name)
    text = text.replace("_", " ")
    # Convert dotted release names (e.g. Shogun.2024.S01.1080p...) into spaced words
    if "." in text and " " not in text.strip():
        text = text.replace(".", " ")
    else:
        text = re.sub(r"(?<!\d)\.(?!\d)", " ", text)
    text = _RELEASE_TOKENS_RE.sub(" ", text)
    text = re.sub(r"\(\s*\)", " ", text)
    text = re.sub(r"\s*-\s*$", "", text)
    text = re.sub(r"\s+", " ", text).strip(" -.")
    return text or folder_name


def normalize_title_key(name: str, strip_year: bool = False) -> str:
    """Normalize a folder/title string for matching local library folders against Drive."""
    text = clean_display_title(name).lower()
    text = _SEASON_RANGE_RE.sub(" ", text)
    if strip_year:
        text = _YEAR_RE.sub(" ", text)
    return _NON_ALNUM_RE.sub(" ", text).strip()


def compute_dir_size(path: Path) -> int:
    total = 0
    if not path.exists():
        return 0
    for root, _, files in os.walk(path):
        for fname in files:
            fpath = Path(root) / fname
            try:
                total += fpath.stat().st_size
            except OSError:
                pass
    return total


def compute_file_md5(path: Path) -> str:
    """Compute hex MD5 digest of a local file using 1 MiB streaming chunks."""
    digest = hashlib.md5()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest().lower()


def inspect_local_folder(path: Path) -> dict[str, Any]:
    """Inspect a local title folder on disk, ignoring macOS junk and *.partial files."""
    summary = {
        "exists": path.is_dir(),
        "total_bytes": 0,
        "total_files": 0,
        "video_count": 0,
        "video_filenames": [],
        "subtitle_count": 0,
        "artwork_count": 0,
        "nfo_count": 0,
        "has_partial": False,
        "verified_local": False,
    }
    if not path.is_dir():
        return summary

    for root, _, files in os.walk(path):
        for fname in files:
            if fname.lower().endswith(".partial"):
                summary["has_partial"] = True
            if is_ignored_filename(fname):
                continue
            fpath = Path(root) / fname
            try:
                size = fpath.stat().st_size
            except OSError:
                continue
            summary["total_bytes"] += size
            summary["total_files"] += 1
            ext = fpath.suffix.lower()
            if ext in VIDEO_EXTENSIONS and size > 0:
                summary["video_count"] += 1
                summary["video_filenames"].append(fname)
            elif ext in SUBTITLE_EXTENSIONS:
                summary["subtitle_count"] += 1
            elif ext in ARTWORK_EXTENSIONS:
                summary["artwork_count"] += 1
            elif ext == ".nfo":
                summary["nfo_count"] += 1

    summary["verified_local"] = summary["video_count"] > 0
    return summary


def artwork_priority(rel_path: str) -> int | None:
    """Return lower-is-better priority for poster/folder artwork filenames."""
    clean = rel_path.replace("\\", "/").lstrip("/")
    fname = clean.rsplit("/", 1)[-1].lower()
    if fname not in POSTER_FILENAMES_PRIORITY:
        return None
    depth_penalty = 0 if "/" not in clean else 100
    return depth_penalty + POSTER_FILENAMES_PRIORITY.index(fname)


def find_local_artwork(local_path: Path) -> Path | None:
    if not local_path.is_dir():
        return None
    try:
        entries = {e.name.lower(): e for e in local_path.iterdir() if e.is_file() and e.stat().st_size > 0}
    except OSError:
        return None
    for name in POSTER_FILENAMES_PRIORITY:
        match = entries.get(name)
        if match:
            return match

    # Fallback for multi-season TV folders (e.g. Show Name/Season 01/poster.jpg)
    best_prio: int | None = None
    best_path: Path | None = None
    try:
        subdirs = sorted((d for d in local_path.iterdir() if d.is_dir() and not d.name.startswith(".")), key=lambda p: p.name.lower())
    except OSError:
        return None
    for subdir in subdirs:
        try:
            sub_entries = {e.name.lower(): e for e in subdir.iterdir() if e.is_file() and e.stat().st_size > 0}
        except OSError:
            continue
        for idx, name in enumerate(POSTER_FILENAMES_PRIORITY):
            match = sub_entries.get(name)
            if match and (best_prio is None or idx < best_prio):
                best_prio = idx
                best_path = match
                if idx == 0:
                    return best_path
    return best_path


def read_local_nfo_metadata(local_path: Path) -> dict[str, Any] | None:
    """Extract title, year, and plot/overview from local Jellyfin/Kodi .nfo if present."""
    if not local_path.is_dir():
        return None
    candidates = [local_path / "movie.nfo", local_path / "tvshow.nfo"]
    candidates.extend(sorted(local_path.glob("*.nfo")))
    seen: set[Path] = set()
    for nfo_path in candidates:
        if nfo_path in seen or not nfo_path.is_file():
            continue
        seen.add(nfo_path)
        try:
            root = ET.parse(nfo_path).getroot()
            title = (root.findtext("title") or "").strip() or None
            year_raw = (root.findtext("year") or "").strip()
            year = int(year_raw) if year_raw.isdigit() else None
            overview = (root.findtext("plot") or root.findtext("outline") or "").strip() or None
            if title or year or overview:
                return {"title": title, "production_year": year, "overview": overview}
        except Exception:
            continue
    return None


class JobCancelledError(RuntimeError):
    """Raised when a queued or active rclone transfer is cancelled by the user."""


class RcloneClient:
    """Wrapper around the rclone CLI for listing, verifying, and copying Drive folders."""

    def __init__(self, db: Database | None = None) -> None:
        self.db = db
        self._catalog_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._provider_cache: dict[tuple[str, str], tuple[str, str]] = {}
        self._cache_lock = asyncio.Lock()
        self._job_sem: asyncio.Semaphore | None = None
        self._active_procs: dict[str, asyncio.subprocess.Process] = {}
        self._cancelled_jobs: set[str] = set()

    def get_bwlimit(self) -> str:
        if self.db is not None:
            return self.db.get_bwlimit(settings.rclone_bwlimit)
        return settings.rclone_bwlimit

    def _get_job_semaphore(self) -> asyncio.Semaphore:
        limit = max(1, settings.max_concurrent_jobs)
        if self._job_sem is None or getattr(self, "_job_sem_limit", None) != limit:
            if not self._active_procs:
                self._job_sem = asyncio.Semaphore(limit)
                self._job_sem_limit = limit
        return self._job_sem

    @staticmethod
    def map_backend_type(backend_type: str | None) -> tuple[str, str]:
        """Map an rclone backend type string to (full_name, short_name)."""
        key = (backend_type or "").strip().lower()
        return RCLONE_PROVIDER_MAP.get(key, DEFAULT_REMOTE_PROVIDER)

    async def get_remote_provider_info(self, remote_spec: str | None = None) -> tuple[str, str]:
        """Detect the configured rclone backend type and return (full_name, short_name)."""
        spec = (remote_spec if remote_spec is not None else settings.rclone_remote).strip()
        if not spec or ":" not in spec:
            return DEFAULT_REMOTE_PROVIDER
        remote_name = spec.split(":", 1)[0].strip()
        if not remote_name:
            return DEFAULT_REMOTE_PROVIDER

        cfg_path = settings.rclone_config_path
        cache_key = (str(cfg_path), remote_name)
        async with self._cache_lock:
            cached = self._provider_cache.get(cache_key)
            if cached is not None:
                return cached

        backend_type = ""
        if cfg_path.is_file():
            try:
                parser = configparser.RawConfigParser()
                parser.read(cfg_path, encoding="utf-8")
                if parser.has_section(remote_name):
                    backend_type = parser.get(remote_name, "type", fallback="").strip().lower()
            except (configparser.Error, OSError):
                backend_type = ""

        if not backend_type:
            try:
                rc, stdout, _ = await self._run("listremotes", "--long", timeout=10.0)
                if rc == 0:
                    for line in stdout.splitlines():
                        parts = line.strip().split()
                        if len(parts) >= 2 and parts[0].rstrip(":") == remote_name:
                            backend_type = parts[1].strip().lower()
                            break
            except Exception:
                backend_type = ""

        provider_pair = self.map_backend_type(backend_type)
        async with self._cache_lock:
            self._provider_cache[cache_key] = provider_pair
        return provider_pair

    async def list_remotes(self) -> dict[str, Any]:
        """List configured rclone remote names from the mounted rclone.conf."""
        cfg_path = settings.rclone_config_path
        exists = cfg_path.is_file()
        remotes: list[str] = []
        error: str | None = None
        if exists:
            try:
                rc, stdout, stderr = await self._run("listremotes")
                if rc == 0:
                    remotes = [line.strip() for line in stdout.splitlines() if line.strip()]
                else:
                    error = stderr.strip() or f"rclone listremotes failed (exit {rc})"
            except Exception as exc:
                error = str(exc)
        return {
            "config_exists": exists,
            "config_path": str(cfg_path),
            "remotes": remotes,
            "error": error,
        }

    async def list_remote_dirs(self, remote_root: str) -> dict[str, Any]:
        """Run `rclone lsd` on a candidate remote root and return subdirectories or a clean error."""
        cleaned = remote_root.strip().rstrip("/")
        if (
            not cleaned
            or ":" not in cleaned
            or cleaned.startswith("-")
            or not cleaned.split(":", 1)[0].strip()
        ):
            raise ValueError("rclone remote root must include a remote prefix (e.g. remote:Media)")

        cfg_path = settings.rclone_config_path
        if not cfg_path.is_file():
            return {
                "ok": False,
                "remote_root": cleaned,
                "folders": [],
                "error": f"rclone.conf not found at {cfg_path}",
            }

        try:
            rc, stdout, stderr = await self._run("lsd", "--", cleaned, timeout=20.0)
        except asyncio.TimeoutError:
            return {
                "ok": False,
                "remote_root": cleaned,
                "folders": [],
                "error": f"Timed out listing folders for {cleaned}",
            }
        except Exception as exc:
            return {
                "ok": False,
                "remote_root": cleaned,
                "folders": [],
                "error": str(exc),
            }

        if rc != 0:
            err_lines = [_RCLONE_LOG_PREFIX_RE.sub("", line.strip()) for line in stderr.splitlines() if line.strip()]
            err_msg = next((line for line in err_lines if not line.startswith("Failed to lsd")), "") or (
                err_lines[-1] if err_lines else f"rclone lsd failed (exit {rc})"
            )
            return {
                "ok": False,
                "remote_root": cleaned,
                "folders": [],
                "error": err_msg,
            }

        folders: list[str] = []
        for line in stdout.splitlines():
            match = _LSD_LINE_RE.match(line)
            if match:
                folders.append(match.group(1).strip())
        return {
            "ok": True,
            "remote_root": cleaned,
            "folders": folders,
            "error": None,
        }

    def is_cancelled(self, job_id: str | None) -> bool:
        return bool(job_id and job_id in self._cancelled_jobs)

    def clear_cancelled(self, job_id: str | None) -> None:
        if job_id:
            self._cancelled_jobs.discard(job_id)

    async def terminate_job_process(self, job_id: str) -> bool:
        """Mark a job cancelled and terminate/kill any active rclone subprocess for it."""
        self._cancelled_jobs.add(job_id)
        proc = self._active_procs.get(job_id)
        if proc is None or proc.returncode is not None:
            return False
        try:
            proc.terminate()
        except ProcessLookupError:
            return False
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except asyncio.TimeoutError:
            try:
                proc.kill()
                await proc.wait()
            except ProcessLookupError:
                pass
        return True

    async def _run(self, *args: str, timeout: float | None = None) -> tuple[int, str, str]:
        proc = await asyncio.create_subprocess_exec(
            "rclone",
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            if timeout is not None:
                stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            else:
                stdout_b, stderr_b = await proc.communicate()
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()
            raise
        return (
            proc.returncode or 0,
            stdout_b.decode("utf-8", errors="replace"),
            stderr_b.decode("utf-8", errors="replace"),
        )

    async def list_category(self, media_type: str, force_refresh: bool = False) -> list[dict[str, Any]]:
        if media_type not in MEDIA_TYPE_MAP:
            raise ValueError(f"Unsupported media_type: {media_type}")

        now = time.monotonic()
        async with self._cache_lock:
            cached = self._catalog_cache.get(media_type)
            if cached and not force_refresh and (now - cached[0]) < settings.catalog_cache_ttl_seconds:
                return cached[1]

        if not settings.rclone_remote:
            raise RuntimeError("rclone remote is not configured; open Settings to set RCLONE_REMOTE")

        remote_subdir = MEDIA_TYPE_MAP[media_type]["remote_subdir"]
        remote_parent = f"{settings.rclone_remote}/{remote_subdir}"
        (rc_dirs, out_dirs, err_dirs), (rc_files, out_files, err_files) = await asyncio.gather(
            self._run("lsjson", "--fast-list", remote_parent),
            self._run("lsjson", "--fast-list", "-R", "--files-only", remote_parent),
        )
        if rc_dirs != 0:
            raise RuntimeError(f"rclone lsjson failed for {remote_parent}: {err_dirs.strip()}")

        folder_sizes: dict[str, int] = {}
        folder_file_counts: dict[str, int] = {}
        folder_video_counts: dict[str, int] = {}
        folder_video_filenames: dict[str, list[str]] = {}
        folder_artwork: dict[str, tuple[int, str]] = {}
        if rc_files == 0:
            for f_entry in json.loads(out_files or "[]"):
                rel_path = str(f_entry.get("Path", "")).replace("\\", "/")
                if "/" not in rel_path:
                    continue
                fname = str(f_entry.get("Name", "")).strip()
                if is_ignored_filename(fname):
                    continue
                top_folder, inner_rel = rel_path.split("/", 1)
                fsize = int(f_entry.get("Size", 0) or 0)
                folder_sizes[top_folder] = folder_sizes.get(top_folder, 0) + fsize
                folder_file_counts[top_folder] = folder_file_counts.get(top_folder, 0) + 1
                if Path(fname).suffix.lower() in VIDEO_EXTENSIONS and fsize > 0:
                    folder_video_counts[top_folder] = folder_video_counts.get(top_folder, 0) + 1
                    folder_video_filenames.setdefault(top_folder, []).append(fname)
                if fsize > 0:
                    prio = artwork_priority(inner_rel)
                    if prio is not None:
                        prev = folder_artwork.get(top_folder)
                        if prev is None or prio < prev[0]:
                            folder_artwork[top_folder] = (prio, inner_rel)

        entries = json.loads(out_dirs or "[]")
        items: list[dict[str, Any]] = []
        for entry in entries:
            if not entry.get("IsDir"):
                continue
            name = str(entry.get("Name", "")).strip()
            if not name or name.startswith("."):
                continue
            vcount = folder_video_counts.get(name, 0)
            art = folder_artwork.get(name)
            items.append(
                {
                    "media_type": media_type,
                    "folder_name": name,
                    "display_title": clean_display_title(name),
                    "norm_key": normalize_title_key(name, strip_year=False),
                    "norm_key_noyear": normalize_title_key(name, strip_year=True),
                    "remote_path": f"{remote_parent}/{name}",
                    "size_bytes": folder_sizes.get(name, 0),
                    "file_count": folder_file_counts.get(name, 0),
                    "video_count": vcount,
                    "video_filenames": folder_video_filenames.get(name, []),
                    "has_video": vcount > 0,
                    "artwork_rel": art[1] if art else None,
                    "mod_time": entry.get("ModTime"),
                    "remote_id": entry.get("ID"),
                }
            )
        items.sort(key=lambda x: x["display_title"].lower())

        async with self._cache_lock:
            self._catalog_cache[media_type] = (time.monotonic(), items)
        return items

    async def list_all_categories(self, force_refresh: bool = False) -> list[dict[str, Any]]:
        movies, shows = await asyncio.gather(
            self.list_category("movie", force_refresh=force_refresh),
            self.list_category("tv", force_refresh=force_refresh),
        )
        combined = movies + shows
        combined.sort(key=lambda x: x["display_title"].lower())
        return combined

    async def invalidate_cache(self, media_type: str | None = None) -> None:
        async with self._cache_lock:
            if media_type:
                self._catalog_cache.pop(media_type, None)
            else:
                self._catalog_cache.clear()
                self._provider_cache.clear()

    async def patch_cached_rename(
        self,
        media_type: str,
        old_folder_name: str,
        new_folder_name: str,
        new_remote_path: str,
    ) -> None:
        """Update a renamed folder directly inside the in-memory catalog cache."""
        async with self._cache_lock:
            cached = self._catalog_cache.get(media_type)
            if not cached:
                return
            _, items = cached
            updated_items: list[dict[str, Any]] = []
            for entry in items:
                if entry.get("folder_name") == old_folder_name:
                    patched = {
                        **entry,
                        "folder_name": new_folder_name,
                        "display_title": clean_display_title(new_folder_name),
                        "norm_key": normalize_title_key(new_folder_name, strip_year=False),
                        "norm_key_noyear": normalize_title_key(new_folder_name, strip_year=True),
                        "remote_path": new_remote_path,
                    }
                    updated_items.append(patched)
                else:
                    updated_items.append(entry)
            updated_items.sort(key=lambda x: x["display_title"].lower())
            self._catalog_cache[media_type] = (time.monotonic(), updated_items)

    async def patch_cached_delete(self, media_type: str, folder_name: str) -> None:
        """Remove a deleted folder directly from the in-memory catalog cache."""
        async with self._cache_lock:
            cached = self._catalog_cache.get(media_type)
            if not cached:
                return
            _, items = cached
            remaining = [entry for entry in items if entry.get("folder_name") != folder_name]
            self._catalog_cache[media_type] = (time.monotonic(), remaining)

    async def list_remote_files(
        self,
        remote_path: str,
        *,
        include_zero_size: bool = False,
        include_hash: bool = False,
    ) -> list[dict[str, Any]]:
        """List all non-hidden files recursively inside a remote Drive folder."""
        args = ["lsjson", "--files-only", "--recursive"]
        if include_hash:
            args.append("--hash")
        args.append(remote_path)
        rc, stdout, stderr = await self._run(*args)
        if rc != 0 and include_hash and "hash" in (stderr or "").lower():
            rc, stdout, stderr = await self._run("lsjson", "--files-only", "--recursive", remote_path)
        if rc != 0:
            raise RuntimeError(f"rclone lsjson verification failed for {remote_path}: {stderr.strip()}")
        raw_files = json.loads(stdout or "[]")
        valid_files: list[dict[str, Any]] = []
        for entry in raw_files:
            if entry.get("IsDir"):
                continue
            name = str(entry.get("Name", "")).strip()
            if is_ignored_filename(name):
                continue
            if not include_zero_size and int(entry.get("Size", 0)) <= 0:
                continue
            valid_files.append(entry)
        return valid_files

    async def verify_all_local_files_on_remote(self, local_path: Path, remote_path: str) -> tuple[bool, str]:
        """Post-export check: confirm every non-ignored local file exists on remote with matching size."""
        remote_files = await self.list_remote_files(remote_path, include_zero_size=True)
        remote_by_rel: dict[str, int] = {
            str(f.get("Path", "")).replace("\\", "/"): int(f.get("Size", 0))
            for f in remote_files
        }

        local_files: list[tuple[str, int]] = []
        for root, _, files in os.walk(local_path):
            for fname in files:
                fpath = Path(root) / fname
                rel = fpath.relative_to(local_path).as_posix()
                if is_ignored_export_relpath(rel):
                    continue
                try:
                    size = fpath.stat().st_size
                except OSError:
                    continue
                local_files.append((rel, size))

        if not local_files:
            return False, "No exportable files found in local folder"

        missing_or_mismatch: list[str] = []
        for rel, size in local_files:
            if rel not in remote_by_rel or remote_by_rel[rel] != size:
                missing_or_mismatch.append(rel)

        if missing_or_mismatch:
            preview = ", ".join(missing_or_mismatch[:3])
            suffix = f" (+{len(missing_or_mismatch) - 3} more)" if len(missing_or_mismatch) > 3 else ""
            return False, f"Missing or size-mismatched on remote: {preview}{suffix}"

        return True, f"Verified all {len(local_files)} file(s) on remote with matching sizes"

    @staticmethod
    def _collect_local_files(local_path: Path) -> tuple[list[tuple[str, str, int, str, Path]], list[tuple[str, str, int, str, Path]]]:
        local_media_files: list[tuple[str, str, int, str, Path]] = []
        local_any_files: list[tuple[str, str, int, str, Path]] = []
        for root, _, files in os.walk(local_path):
            for fname in files:
                if is_ignored_filename(fname):
                    continue
                fpath = Path(root) / fname
                try:
                    size = fpath.stat().st_size
                except OSError:
                    continue
                if size <= 0:
                    continue
                rel = fpath.relative_to(local_path).as_posix()
                ext = fpath.suffix.lower()
                entry = (rel, fname, size, ext, fpath)
                local_any_files.append(entry)
                if ext in VIDEO_EXTENSIONS:
                    local_media_files.append(entry)
        return local_media_files, local_any_files

    @staticmethod
    def _extract_remote_md5(entry: dict[str, Any]) -> str:
        hashes = entry.get("Hashes")
        if not isinstance(hashes, dict):
            return ""
        for key, val in hashes.items():
            if str(key).strip().lower() == "md5" and isinstance(val, str) and val.strip():
                return val.strip().lower()
        return ""

    async def collect_video_comparison(
        self, local_path: Path, remote_path: str
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Collect non-empty local and remote video filenames/sizes for mismatch comparison."""
        remote_files = await self.list_remote_files(remote_path)
        local_media_files, _ = self._collect_local_files(local_path)
        local_videos = sorted(
            ({"name": rel, "size_bytes": size} for rel, _, size, _, _ in local_media_files),
            key=lambda item: item["name"].lower(),
        )
        remote_videos: list[dict[str, Any]] = []
        for entry in remote_files:
            rel = str(entry.get("Path", "")).replace("\\", "/").lstrip("/")
            fname = str(entry.get("Name", "")).strip() or Path(rel).name
            size = int(entry.get("Size", 0))
            if size > 0 and Path(fname).suffix.lower() in VIDEO_EXTENSIONS:
                remote_videos.append({"name": rel or fname, "size_bytes": size})
        remote_videos.sort(key=lambda item: item["name"].lower())
        return local_videos, remote_videos

    async def verify_local_backed_up_on_remote(self, local_path: Path, remote_path: str) -> tuple[bool, str]:
        """Safety check: confirm every local video file (or file) exists on remote via rclone lsjson."""
        remote_files = await self.list_remote_files(remote_path, include_hash=True)
        if not remote_files:
            return False, f"No non-empty files found on remote '{remote_path}'"

        remote_entries: list[dict[str, Any]] = []
        for idx, entry in enumerate(remote_files):
            rel = str(entry.get("Path", "")).replace("\\", "/").lstrip("/")
            fname = str(entry.get("Name", "")).strip() or Path(rel).name
            size = int(entry.get("Size", 0))
            remote_entries.append(
                {
                    "idx": idx,
                    "rel": rel,
                    "name": fname,
                    "size": size,
                    "ext": Path(fname).suffix.lower(),
                    "md5": self._extract_remote_md5(entry),
                }
            )

        local_media_files, local_any_files = self._collect_local_files(local_path)
        files_to_verify = local_media_files or local_any_files
        if not files_to_verify:
            # Local directory has no media/non-empty files; remote presence already confirmed above.
            return True, f"Verified {len(remote_files)} remote file(s)"

        matched_remote_indices: set[int] = set()
        unmatched_local: list[tuple[str, str, int, str, Path]] = []

        # Pass 1: primary match on exact relative path + exact byte size (1-to-1).
        for local_item in files_to_verify:
            rel, fname, size, ext, fpath = local_item
            match = next(
                (
                    r
                    for r in remote_entries
                    if r["idx"] not in matched_remote_indices and r["rel"] == rel and r["size"] == size
                ),
                None,
            )
            if match is not None:
                matched_remote_indices.add(match["idx"])
            else:
                unmatched_local.append(local_item)

        # Pass 2: renamed-file fallback on exact byte size + same extension (+ MD5 when available).
        missing: list[str] = []
        is_media_mode = bool(local_media_files)
        for rel, fname, size, ext, fpath in unmatched_local:
            candidates = [
                r
                for r in remote_entries
                if r["idx"] not in matched_remote_indices
                and r["size"] == size
                and (r["ext"] == ext if is_media_mode else r["name"] == fname)
            ]
            if not candidates:
                missing.append(rel)
                continue

            if any(c["md5"] for c in candidates):
                local_md5 = await asyncio.to_thread(compute_file_md5, fpath)
                chosen = next((c for c in candidates if c["md5"] == local_md5), None)
                if chosen is None:
                    chosen = next((c for c in candidates if not c["md5"]), None)
            else:
                chosen = candidates[0]

            if chosen is not None:
                matched_remote_indices.add(chosen["idx"])
            else:
                missing.append(rel)

        if missing:
            preview = ", ".join(missing[:3])
            suffix = f" (+{len(missing) - 3} more)" if len(missing) > 3 else ""
            return False, f"Missing or size-mismatched on remote: {preview}{suffix}"

        return True, f"Verified {len(files_to_verify)} local file(s) match remote"

    @staticmethod
    def _build_copy_cmd(
        src: str,
        dst: str,
        *,
        extra_excludes: tuple[str, ...] = (),
        bwlimit: str = "off",
    ) -> list[str]:
        cmd = [
            "rclone",
            "copy",
            src,
            dst,
            "--transfers",
            "4",
            "--checkers",
            "8",
            "--exclude",
            "._*",
            "--exclude",
            ".DS_Store",
            "--exclude",
            "Thumbs.db",
            "--exclude",
            "desktop.ini",
        ]
        for pattern in extra_excludes:
            cmd.extend(["--exclude", pattern])
        cleaned_bw = bwlimit.strip()
        if cleaned_bw and cleaned_bw.lower() != "off":
            cmd.extend(["--bwlimit", cleaned_bw])
        cmd.extend([
            "--use-json-log",
            "--stats",
            "1s",
            "--stats-log-level",
            "INFO",
            "-v",
        ])
        return cmd

    async def _run_rclone_copy(
        self,
        src: str,
        dst: str,
        *,
        job_id: str | None = None,
        extra_excludes: tuple[str, ...] = (),
        progress_cb: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        on_started: Callable[[], Any] | None = None,
        ensure_local_dir: Path | None = None,
    ) -> None:
        if self.is_cancelled(job_id):
            raise JobCancelledError("Cancelled by user")

        async with self._get_job_semaphore():
            if self.is_cancelled(job_id):
                raise JobCancelledError("Cancelled by user")

            if ensure_local_dir is not None:
                ensure_local_dir.mkdir(parents=True, exist_ok=True)

            if on_started is not None:
                started_res = on_started()
                if inspect.isawaitable(started_res):
                    await started_res

            cmd = self._build_copy_cmd(
                src,
                dst,
                extra_excludes=extra_excludes,
                bwlimit=self.get_bwlimit(),
            )
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            if job_id:
                self._active_procs[job_id] = proc

            if self.is_cancelled(job_id):
                await self.terminate_job_process(job_id)

            stderr_tail: list[str] = []
            assert proc.stderr is not None
            try:
                while True:
                    line_b = await proc.stderr.readline()
                    if not line_b:
                        break
                    line = line_b.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue

                    parsed_stats: dict[str, Any] | None = None
                    try:
                        log_obj = json.loads(line)
                        if isinstance(log_obj, dict) and isinstance(log_obj.get("stats"), dict):
                            stats = log_obj["stats"]
                            bytes_done = int(stats.get("bytes", 0) or 0)
                            total_bytes = int(stats.get("totalBytes", 0) or 0)
                            speed_bps = float(stats.get("speed", 0.0) or 0.0)
                            raw_eta = stats.get("eta")
                            eta_seconds = int(round(float(raw_eta))) if raw_eta is not None else None
                            percent = (
                                round(min(100.0, max(0.0, (bytes_done / total_bytes) * 100.0)), 1)
                                if total_bytes > 0
                                else 0.0
                            )
                            parsed_stats = {
                                "bytes_transferred": bytes_done,
                                "total_bytes": total_bytes,
                                "percent": percent,
                                "speed_bps": speed_bps,
                                "eta_seconds": eta_seconds,
                                "transfers": int(stats.get("transfers", 0) or 0),
                                "total_transfers": int(stats.get("totalTransfers", 0) or 0),
                            }
                        elif isinstance(log_obj, dict) and log_obj.get("level") in {"error", "critical"}:
                            stderr_tail.append(str(log_obj.get("msg", line)))
                    except json.JSONDecodeError:
                        stderr_tail.append(line)

                    if len(stderr_tail) > 20:
                        stderr_tail.pop(0)

                    if progress_cb and parsed_stats is not None:
                        await progress_cb(parsed_stats)

                rc = await proc.wait()
            except asyncio.CancelledError:
                if proc.returncode is None:
                    try:
                        proc.terminate()
                        await asyncio.wait_for(proc.wait(), timeout=2.0)
                    except (ProcessLookupError, asyncio.TimeoutError):
                        try:
                            proc.kill()
                            await proc.wait()
                        except ProcessLookupError:
                            pass
                raise
            finally:
                if job_id:
                    self._active_procs.pop(job_id, None)

            if self.is_cancelled(job_id):
                raise JobCancelledError("Cancelled by user")
            if rc != 0:
                detail = " | ".join(stderr_tail[-4:]) or f"rclone exited with code {rc}"
                raise RuntimeError(detail)

    async def copy_folder(
        self,
        remote_path: str,
        local_path: Path,
        progress_cb: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        *,
        job_id: str | None = None,
        on_started: Callable[[], Any] | None = None,
    ) -> None:
        """Copy the full title folder (video, subtitles, artwork, .nfo, subfolders) from Drive to local."""
        await self._run_rclone_copy(
            remote_path,
            str(local_path),
            job_id=job_id,
            progress_cb=progress_cb,
            on_started=on_started,
            ensure_local_dir=local_path,
        )

    async def export_folder(
        self,
        local_path: Path,
        remote_path: str,
        progress_cb: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        *,
        job_id: str | None = None,
        on_started: Callable[[], Any] | None = None,
    ) -> None:
        """Upload a local title folder to Drive, excluding junk, temp files, and transient Jellyfin sidecars."""
        await self._run_rclone_copy(
            str(local_path),
            remote_path,
            job_id=job_id,
            extra_excludes=EXPORT_EXCLUDES,
            progress_cb=progress_cb,
            on_started=on_started,
        )

    async def copy_single_file(self, remote_file_path: str, local_dest: Path) -> bool:
        """Download a single artwork file (e.g. poster.jpg) from Drive to local cache."""
        local_dest.parent.mkdir(parents=True, exist_ok=True)
        rc, _, _ = await self._run("copyto", remote_file_path, str(local_dest))
        return rc == 0 and local_dest.is_file() and local_dest.stat().st_size > 0

    async def rename_folder(self, old_remote_path: str, new_remote_path: str) -> None:
        """Instant server-side rename of a Drive folder via rclone moveto."""
        rc, _, stderr = await self._run("moveto", old_remote_path, new_remote_path)
        if rc != 0:
            detail = stderr.strip() or f"rclone moveto exited with code {rc}"
            raise RuntimeError(detail)

    @staticmethod
    def validate_remote_child_path(remote_path: str) -> str:
        """Ensure remote_path is a direct child of configured Movies or TV remote root."""
        if not settings.rclone_remote:
            raise ValueError("rclone remote is not configured")
        cleaned = (remote_path or "").strip().rstrip("/")
        allowed_roots = [
            f"{settings.rclone_remote}/{cfg['remote_subdir']}".rstrip("/")
            for cfg in MEDIA_TYPE_MAP.values()
        ]
        for root in allowed_roots:
            prefix = f"{root}/"
            if cleaned.startswith(prefix):
                rel = cleaned[len(prefix) :]
                if not rel or "/" in rel or "\\" in rel or rel in {".", ".."}:
                    raise ValueError(
                        "remote_path must point to a direct folder under Movies/ or Shows/ (cannot delete nested or traversal path)"
                    )
                return cleaned
        raise ValueError(
            "remote_path must be a direct child of the configured Movies or TV remote root (refusing root or external path)"
        )

    async def delete_remote_folder(self, remote_path: str) -> None:
        """Permanently purge a direct child folder on Google Drive via rclone purge."""
        validated = self.validate_remote_child_path(remote_path)
        rc, _, stderr = await self._run("purge", validated)
        if rc != 0:
            detail = stderr.strip() or f"rclone purge exited with code {rc}"
            raise RuntimeError(detail)
