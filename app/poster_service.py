from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import shutil
from pathlib import Path
from typing import Any

import httpx

from .config import settings
from .db import Database
from .jellyfin_client import JellyfinClient, extract_year_from_name
from .rclone_client import (
    VIDEO_EXTENSIONS,
    RcloneClient,
    clean_display_title,
    find_local_artwork,
    read_local_nfo_metadata,
)

logger = logging.getLogger("drivearr.posters")

_SAFE_KEY_RE = re.compile(r"^(?:movie|tv)_[0-9a-f]{20}$")
_SEASON_TAG_RE = re.compile(
    r"\b(?:Season\s*\d+(?:\s*-\s*\d+)?|S\d{1,2}(?:E\d{1,3}|(?:-S?\d{1,2}))?)\b",
    re.IGNORECASE,
)
_RELEASE_CUT_RE = re.compile(
    r"\b(?:1080p|720p|2160p|4k|uhd|bluray|blu-ray|bdrip|brrip|webrip|web-dl|webdl|"
    r"hdtv|x264|x265|hevc|10bit|8bit|ddp5|atmos|complete|repack|tigole|yts|iextv)\b",
    re.IGNORECASE,
)
_YEAR_RE = re.compile(r"\b(19\d{2}|20[0-2]\d)\b")
_CTYPE_TO_EXT = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}


def extract_tmdb_query(folder_name: str) -> tuple[str, int | None]:
    """Clean release/season tags from folder_name and extract (title, year) for TMDB search."""
    matches = list(_YEAR_RE.finditer(folder_name))
    year = int(matches[-1].group(1)) if matches else None

    text = re.sub(r"\[[^\]]*\]", " ", folder_name)
    text = text.replace("_", " ").replace(".", " ")

    # If a release year appears after a non-empty title prefix, take the prefix before the year.
    year_matches = list(_YEAR_RE.finditer(text))
    if year_matches:
        ym = year_matches[-1]
        prefix = text[: ym.start()].strip(" (-–.")
        # Handle cases like "Pride and Prejudice (BBC -1995)"
        prefix = re.sub(r"\(\s*BBC\s*$", "", prefix, flags=re.IGNORECASE).strip(" (-–.")
        if len(prefix) >= 2:
            text = prefix
            year = int(ym.group(1))

    for cut_re in (_SEASON_TAG_RE, _RELEASE_CUT_RE):
        m = cut_re.search(text)
        if m and m.start() >= 2:
            text = text[: m.start()]

    text = clean_display_title(text)
    text = re.sub(r"\(\s*[-–]?\s*\)", " ", text)
    text = re.sub(r"\s+", " ", text).strip(" -.")
    return (text or folder_name), year


def make_cache_key(media_type: str, folder_name: str) -> str:
    prefix = media_type if media_type in {"movie", "tv"} else "movie"
    digest = hashlib.sha1(f"{prefix}:{folder_name}".encode("utf-8")).hexdigest()[:20]
    return f"{prefix}_{digest}"


def is_valid_cache_key(cache_key: str) -> bool:
    return bool(_SAFE_KEY_RE.match(cache_key))


def validate_artwork_rel(artwork_rel: str | None) -> str | None:
    """Validate a relative remote artwork path, rejecting traversal or absolute paths."""
    if artwork_rel is None:
        return None
    cleaned = artwork_rel.strip()
    if not cleaned:
        return None
    if "\\" in cleaned or "\x00" in cleaned or cleaned.startswith("/"):
        raise ValueError("Invalid artwork_rel: must be a relative forward-slash path")
    parts = cleaned.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ValueError("Invalid artwork_rel: path traversal or empty segments are not allowed")
    return cleaned


class PosterService:
    """Fetches and caches posters & metadata from Jellyfin, local folders, and Drive artwork."""

    def __init__(
        self,
        db: Database,
        rclone: RcloneClient,
        jellyfin: JellyfinClient,
        cache_dir: Path | None = None,
    ) -> None:
        self.db = db
        self.rclone = rclone
        self.jellyfin = jellyfin
        self.cache_dir = (cache_dir or settings.poster_cache_dir).resolve()
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._sem = asyncio.Semaphore(4)
        self._tmdb_sem = asyncio.Semaphore(2)
        self._locks: dict[str, asyncio.Lock] = {}

    def _lock_for(self, cache_key: str) -> asyncio.Lock:
        lock = self._locks.get(cache_key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[cache_key] = lock
        return lock

    def _delete_cached_poster_files(self, cache_key: str, poster_filename: str | None = None) -> None:
        candidates: list[Path] = []
        if poster_filename:
            candidates.append((self.cache_dir / str(poster_filename)).resolve())
        for path in self.cache_dir.glob(f"{cache_key}.*"):
            candidates.append(path.resolve())
        for candidate in candidates:
            if candidate.parent != self.cache_dir:
                continue
            try:
                if candidate.is_file():
                    candidate.unlink()
            except OSError:
                pass

    def purge_cache_entry(self, cache_key: str) -> bool:
        removed = self.db.delete_media_metadata(cache_key)
        self._delete_cached_poster_files(
            cache_key,
            removed.get("poster_filename") if removed else None,
        )
        return removed is not None

    def purge_cache_entries(self, cache_keys: list[str]) -> int:
        removed_rows = self.db.delete_media_metadata_keys(cache_keys)
        for row in removed_rows:
            self._delete_cached_poster_files(row["cache_key"], row.get("poster_filename"))
        for key in cache_keys:
            self._delete_cached_poster_files(key, None)
        return len(removed_rows)

    def resolve_cached_file(self, meta: dict[str, Any] | None) -> Path | None:
        if not meta:
            return None
        fname = meta.get("poster_filename")
        if not fname:
            return None
        candidate = (self.cache_dir / str(fname)).resolve()
        if candidate.parent != self.cache_dir or not candidate.is_file():
            return None
        if candidate.stat().st_size <= 0:
            return None
        return candidate

    async def _search_tmdb_endpoint(
        self,
        endpoint: str,
        query_title: str,
        year: int | None,
        is_movie: bool,
        folder_name: str,
    ) -> list[dict[str, Any]]:
        api_key = settings.tmdb_api_key
        base_params: dict[str, str] = {
            "api_key": api_key,
            "query": query_title,
            "include_adult": "false",
        }
        year_params: dict[str, str] = {}
        if year is not None:
            if is_movie:
                year_params["year"] = str(year)
                year_params["primary_release_year"] = str(year)
            else:
                year_params["first_air_date_year"] = str(year)

        async with self._tmdb_sem:
            for attempt in range(3):
                try:
                    async with httpx.AsyncClient(base_url="https://api.themoviedb.org/3", timeout=15.0) as client:
                        results: list[dict[str, Any]] = []
                        if year_params:
                            resp = await client.get(endpoint, params={**base_params, **year_params})
                            if resp.status_code == 200:
                                results = resp.json().get("results") or []
                        if not results:
                            resp = await client.get(endpoint, params=base_params)
                            if resp.status_code == 200:
                                results = resp.json().get("results") or []
                        return results
                except Exception as exc:
                    if attempt == 2:
                        logger.warning("TMDB search failed for %s (%s): %r", folder_name, query_title, exc)
                        return []
                    await asyncio.sleep(0.4 * (attempt + 1))
        return []

    async def _fetch_from_tmdb(
        self,
        media_type: str,
        folder_name: str,
        remote_path: str | None = None,
        local_path: Path | None = None,
        *,
        title_override: str | None = None,
        year_override: int | None = None,
        allow_cross_type_fallback: bool = True,
    ) -> dict[str, Any] | None:
        if not settings.tmdb_api_key:
            return None

        parsed_title, parsed_year = extract_tmdb_query(folder_name)
        query_title = (title_override or "").strip() or parsed_title
        year = year_override if year_override is not None else parsed_year
        is_movie = media_type == "movie"
        endpoint = "/search/movie" if is_movie else "/search/tv"

        results = await self._search_tmdb_endpoint(endpoint, query_title, year, is_movie, folder_name)

        # Fallback 1: If folder name has a typo (e.g. Buffalo.Sodiers), try a descriptive video stem.
        def _is_usable_video_query(v_title: str) -> bool:
            stripped = v_title.strip()
            if len(stripped) < 2:
                return False
            if re.fullmatch(r"(?:s\d{1,2})?\s*(?:e|ep|episode)?\s*\d+(?:\s*[-–].*)?", stripped, re.I):
                return False
            return True

        if not results and remote_path:
            try:
                remote_files = await self.rclone.list_remote_files(remote_path)
                videos = [
                    f for f in remote_files
                    if Path(str(f.get("Name", ""))).suffix.lower() in VIDEO_EXTENSIONS
                ]
                if videos:
                    main_video = max(videos, key=lambda f: int(f.get("Size", 0) or 0))
                    v_title, v_year = extract_tmdb_query(Path(str(main_video["Name"])).stem)
                    if _is_usable_video_query(v_title) and (v_title, v_year) != (query_title, year):
                        query_title, year = v_title, v_year
                        results = await self._search_tmdb_endpoint(endpoint, query_title, year, is_movie, folder_name)
            except Exception as exc:
                logger.debug("Video-filename TMDB fallback skipped for %s: %r", folder_name, exc)

        if not results and local_path and local_path.is_dir():
            try:
                local_videos: list[Path] = [
                    p for p in local_path.iterdir()
                    if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS and p.stat().st_size > 0
                ]
                if not local_videos:
                    for sub in local_path.iterdir():
                        if sub.is_dir() and not sub.name.startswith("."):
                            local_videos.extend(
                                p for p in sub.iterdir()
                                if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS and p.stat().st_size > 0
                            )
                if local_videos:
                    main_video = max(local_videos, key=lambda f: f.stat().st_size)
                    v_title, v_year = extract_tmdb_query(main_video.stem)
                    if _is_usable_video_query(v_title) and (v_title, v_year) != (query_title, year):
                        query_title, year = v_title, v_year
                        results = await self._search_tmdb_endpoint(endpoint, query_title, year, is_movie, folder_name)
            except Exception as exc:
                logger.debug("Local video TMDB fallback skipped for %s: %r", folder_name, exc)

        # Fallback 2: Handle TV season folders accidentally placed under Movies/.
        if not results and allow_cross_type_fallback and is_movie and _SEASON_TAG_RE.search(folder_name):
            results = await self._search_tmdb_endpoint("/search/tv", query_title, year, False, folder_name)

        if not results:
            return None

        # Prefer matching year (within +-1) with a poster_path, then any result with a poster_path
        chosen: dict[str, Any] | None = None
        if year is not None:
            for cand in results:
                dstr = str(cand.get("release_date") or cand.get("first_air_date") or "")
                cyear = int(dstr[:4]) if len(dstr) >= 4 and dstr[:4].isdigit() else None
                if cyear is not None and abs(cyear - year) <= 1 and cand.get("poster_path"):
                    chosen = cand
                    break
        if chosen is None:
            chosen = next((c for c in results if c.get("poster_path")), results[0])

        tmdb_title = (chosen.get("title") or chosen.get("name") or "").strip() or None
        date_str = str(chosen.get("release_date") or chosen.get("first_air_date") or "")
        tmdb_year = int(date_str[:4]) if len(date_str) >= 4 and date_str[:4].isdigit() else year
        tmdb_overview = (chosen.get("overview") or "").strip() or None
        poster_path = chosen.get("poster_path")

        img_bytes: bytes | None = None
        img_ctype = "image/jpeg"
        if poster_path:
            async with self._tmdb_sem:
                for attempt in range(2):
                    try:
                        async with httpx.AsyncClient(timeout=15.0) as client:
                            img_resp = await client.get(f"https://image.tmdb.org/t/p/w342{poster_path}")
                            if img_resp.status_code == 200 and img_resp.content:
                                img_bytes = img_resp.content
                                img_ctype = img_resp.headers.get("content-type", "image/jpeg").split(";")[0].strip()
                        break
                    except Exception as exc:
                        if attempt == 1:
                            logger.warning("TMDB poster download failed for %s: %r", poster_path, exc)
                        else:
                            await asyncio.sleep(0.3)

        return {
            "title": tmdb_title,
            "production_year": tmdb_year,
            "overview": tmdb_overview,
            "img_bytes": img_bytes,
            "img_ctype": img_ctype,
        }

    async def ensure_cached(
        self,
        *,
        media_type: str,
        folder_name: str,
        local_path: Path | None = None,
        remote_path: str | None = None,
        jellyfin_paths: list[str] | None = None,
        artwork_rel: str | None = None,
        jf_item: dict[str, Any] | None = None,
        force_jellyfin_refresh: bool = False,
    ) -> dict[str, Any]:
        artwork_rel = validate_artwork_rel(artwork_rel)
        cache_key = make_cache_key(media_type, folder_name)
        lock = self._lock_for(cache_key)

        async with lock:
            existing = self.db.get_media_metadata(cache_key)
            folder_year = extract_year_from_name(folder_name)
            if (
                existing
                and folder_year is not None
                and existing.get("production_year") is not None
                and abs(int(existing["production_year"]) - folder_year) > 1
            ):
                existing = None
            existing_file = self.resolve_cached_file(existing)

            if jf_item is None and (jellyfin_paths or folder_name):
                jf_index = await self.jellyfin.get_library_index(force_refresh=force_jellyfin_refresh)
                jf_item = self.jellyfin.match_library_item(
                    jf_index,
                    jellyfin_paths=jellyfin_paths,
                    media_type=media_type,
                    folder_name=folder_name,
                )

            # Fast return if already cached from Jellyfin or already has a file & no Jellyfin/TMDB enrichment needed
            if (
                existing
                and existing_file
                and (existing.get("poster_source") == "jellyfin" or jf_item is None)
                and (existing.get("overview") or not settings.tmdb_api_key or existing.get("poster_source") == "tmdb")
            ):
                if jf_item and (not existing.get("overview") or not existing.get("jellyfin_item_id")):
                    return self.db.upsert_media_metadata(
                        cache_key=cache_key,
                        media_type=media_type,
                        folder_name=folder_name,
                        local_path=str(local_path) if local_path else None,
                        remote_path=remote_path,
                        jellyfin_item_id=str(jf_item["Id"]) if jf_item.get("Id") else None,
                        title=jf_item.get("Name"),
                        production_year=jf_item.get("ProductionYear"),
                        overview=jf_item.get("Overview"),
                        remote_artwork_rel=artwork_rel,
                    )
                return existing

            title: str | None = None
            production_year: int | None = None
            overview: str | None = None
            jellyfin_item_id: str | None = None
            poster_filename: str | None = existing_file.name if existing_file else None
            poster_source: str = existing.get("poster_source", "none") if existing and existing_file else "none"

            # 1. Try Jellyfin metadata + Primary image
            if jf_item:
                jellyfin_item_id = str(jf_item["Id"]) if jf_item.get("Id") else None
                title = jf_item.get("Name") or title
                production_year = jf_item.get("ProductionYear") or production_year
                overview = jf_item.get("Overview") or overview

                if jellyfin_item_id and jf_item.get("ImageTags", {}).get("Primary"):
                    async with self._sem:
                        fetched = await self.jellyfin.fetch_primary_image(jellyfin_item_id, max_width=300)
                    if fetched:
                        img_bytes, ctype = fetched
                        ext = _CTYPE_TO_EXT.get(ctype.lower(), ".jpg")
                        fname = f"{cache_key}{ext}"
                        dest = (self.cache_dir / fname).resolve()
                        if dest.parent == self.cache_dir:
                            await asyncio.to_thread(dest.write_bytes, img_bytes)
                            poster_filename = fname
                            poster_source = "jellyfin"

            # 2. Local folder metadata (.nfo) & artwork fallback (poster.jpg / folder.jpg)
            if local_path and local_path.is_dir():
                if not title or not overview:
                    nfo = await asyncio.to_thread(read_local_nfo_metadata, local_path)
                    if nfo:
                        title = title or nfo.get("title")
                        production_year = production_year or nfo.get("production_year")
                        overview = overview or nfo.get("overview")

                if not poster_filename:
                    local_art = await asyncio.to_thread(find_local_artwork, local_path)
                    if local_art:
                        ext = local_art.suffix.lower() or ".jpg"
                        fname = f"{cache_key}{ext}"
                        dest = (self.cache_dir / fname).resolve()
                        if dest.parent == self.cache_dir:
                            await asyncio.to_thread(shutil.copy2, local_art, dest)
                            poster_filename = fname
                            poster_source = "local_art"

            # 3. Remote folder artwork fallback (poster.jpg / folder.jpg on remote)
            stored_art_rel: str | None = None
            if existing and existing.get("remote_artwork_rel"):
                try:
                    stored_art_rel = validate_artwork_rel(existing.get("remote_artwork_rel"))
                except ValueError:
                    stored_art_rel = None
            effective_art_rel = artwork_rel or stored_art_rel
            effective_remote = remote_path or (existing.get("remote_path") if existing else None)
            if not poster_filename and effective_remote and effective_art_rel:
                ext = Path(effective_art_rel).suffix.lower() or ".jpg"
                fname = f"{cache_key}{ext}"
                dest = (self.cache_dir / fname).resolve()
                if dest.parent == self.cache_dir:
                    async with self._sem:
                        ok = await self.rclone.copy_single_file(f"{effective_remote}/{effective_art_rel}", dest)
                    if ok:
                        poster_filename = fname
                        poster_source = "drive_art"

            # 4. TMDB API v3 fallback for metadata and/or poster when configured
            if settings.tmdb_api_key and (not poster_filename or not overview):
                tmdb = await self._fetch_from_tmdb(
                    media_type,
                    folder_name,
                    remote_path=effective_remote,
                    local_path=local_path,
                )
                if tmdb:
                    title = title or tmdb.get("title")
                    production_year = production_year or tmdb.get("production_year")
                    overview = overview or tmdb.get("overview")
                    if not poster_filename and tmdb.get("img_bytes"):
                        ext = _CTYPE_TO_EXT.get(str(tmdb.get("img_ctype", "")).lower(), ".jpg")
                        fname = f"{cache_key}{ext}"
                        dest = (self.cache_dir / fname).resolve()
                        if dest.parent == self.cache_dir:
                            await asyncio.to_thread(dest.write_bytes, tmdb["img_bytes"])
                            poster_filename = fname
                            poster_source = "tmdb"

            return self.db.upsert_media_metadata(
                cache_key=cache_key,
                media_type=media_type,
                folder_name=folder_name,
                local_path=str(local_path) if local_path else None,
                remote_path=effective_remote,
                jellyfin_item_id=jellyfin_item_id,
                title=title or clean_display_title(folder_name),
                production_year=production_year or extract_year_from_name(folder_name),
                overview=overview,
                poster_filename=poster_filename,
                poster_source=poster_source,
                remote_artwork_rel=effective_art_rel,
            )

    async def refresh_metadata(
        self,
        *,
        media_type: str,
        folder_name: str,
        title: str | None = None,
        year: int | None = None,
        local_path: Path | None = None,
        remote_path: str | None = None,
        jellyfin_paths: list[str] | None = None,
        artwork_rel: str | None = None,
        jf_item: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Purge cached metadata + poster for this item and re-fetch fresh TMDB/artwork data."""
        artwork_rel = validate_artwork_rel(artwork_rel)
        cache_key = make_cache_key(media_type, folder_name)
        lock = self._lock_for(cache_key)

        async with lock:
            self.purge_cache_entry(cache_key)

            if jf_item is None and (jellyfin_paths or folder_name):
                jf_index = await self.jellyfin.get_library_index(force_refresh=True)
                jf_item = self.jellyfin.match_library_item(
                    jf_index,
                    jellyfin_paths=jellyfin_paths,
                    media_type=media_type,
                    folder_name=folder_name,
                )

            resolved_title: str | None = None
            production_year: int | None = None
            overview: str | None = None
            jellyfin_item_id: str | None = str(jf_item["Id"]) if jf_item and jf_item.get("Id") else None
            poster_filename: str | None = None
            poster_source: str = "none"

            # 1. Explicitly re-fetch fresh TMDB metadata and poster for the given media_type
            if settings.tmdb_api_key:
                tmdb = await self._fetch_from_tmdb(
                    media_type,
                    folder_name,
                    remote_path=remote_path,
                    local_path=local_path,
                    title_override=title,
                    year_override=year,
                    allow_cross_type_fallback=False,
                )
                if tmdb:
                    resolved_title = tmdb.get("title") or resolved_title
                    production_year = tmdb.get("production_year") or production_year
                    overview = tmdb.get("overview") or overview
                    if tmdb.get("img_bytes"):
                        ext = _CTYPE_TO_EXT.get(str(tmdb.get("img_ctype", "")).lower(), ".jpg")
                        fname = f"{cache_key}{ext}"
                        dest = (self.cache_dir / fname).resolve()
                        if dest.parent == self.cache_dir:
                            await asyncio.to_thread(dest.write_bytes, tmdb["img_bytes"])
                            poster_filename = fname
                            poster_source = "tmdb"

            # 2. Fill any remaining fields/poster from Jellyfin, local art/nfo, or Drive art
            if jf_item:
                resolved_title = resolved_title or jf_item.get("Name")
                production_year = production_year or jf_item.get("ProductionYear")
                overview = overview or jf_item.get("Overview")
                if not poster_filename and jellyfin_item_id and jf_item.get("ImageTags", {}).get("Primary"):
                    async with self._sem:
                        fetched = await self.jellyfin.fetch_primary_image(jellyfin_item_id, max_width=300)
                    if fetched:
                        img_bytes, ctype = fetched
                        ext = _CTYPE_TO_EXT.get(ctype.lower(), ".jpg")
                        fname = f"{cache_key}{ext}"
                        dest = (self.cache_dir / fname).resolve()
                        if dest.parent == self.cache_dir:
                            await asyncio.to_thread(dest.write_bytes, img_bytes)
                            poster_filename = fname
                            poster_source = "jellyfin"

            if local_path and local_path.is_dir():
                if not resolved_title or not overview:
                    nfo = await asyncio.to_thread(read_local_nfo_metadata, local_path)
                    if nfo:
                        resolved_title = resolved_title or nfo.get("title")
                        production_year = production_year or nfo.get("production_year")
                        overview = overview or nfo.get("overview")
                if not poster_filename:
                    local_art = await asyncio.to_thread(find_local_artwork, local_path)
                    if local_art:
                        ext = local_art.suffix.lower() or ".jpg"
                        fname = f"{cache_key}{ext}"
                        dest = (self.cache_dir / fname).resolve()
                        if dest.parent == self.cache_dir:
                            await asyncio.to_thread(shutil.copy2, local_art, dest)
                            poster_filename = fname
                            poster_source = "local_art"

            if not poster_filename and remote_path and artwork_rel:
                ext = Path(artwork_rel).suffix.lower() or ".jpg"
                fname = f"{cache_key}{ext}"
                dest = (self.cache_dir / fname).resolve()
                if dest.parent == self.cache_dir:
                    async with self._sem:
                        ok = await self.rclone.copy_single_file(f"{remote_path}/{artwork_rel}", dest)
                    if ok:
                        poster_filename = fname
                        poster_source = "drive_art"

            return self.db.upsert_media_metadata(
                cache_key=cache_key,
                media_type=media_type,
                folder_name=folder_name,
                local_path=str(local_path) if local_path else None,
                remote_path=remote_path,
                jellyfin_item_id=jellyfin_item_id,
                title=resolved_title or clean_display_title(folder_name),
                production_year=production_year or extract_year_from_name(folder_name),
                overview=overview,
                poster_filename=poster_filename,
                poster_source=poster_source,
                remote_artwork_rel=artwork_rel,
            )

    async def snapshot_before_delete(
        self,
        *,
        media_type: str,
        folder_name: str,
        local_path: Path,
        remote_path: str,
        jellyfin_path: str,
    ) -> dict[str, Any]:
        """Cache Jellyfin metadata/poster (or local poster.jpg/folder.jpg) before deleting local files."""
        return await self.ensure_cached(
            media_type=media_type,
            folder_name=folder_name,
            local_path=local_path,
            remote_path=remote_path,
            jellyfin_paths=[jellyfin_path],
            force_jellyfin_refresh=True,
        )
