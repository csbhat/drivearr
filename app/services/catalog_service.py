from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

from ..config import MEDIA_TYPE_MAP, settings
from ..jellyfin_client import extract_year_from_name
from ..poster_service import make_cache_key
from ..rclone_client import (
    clean_display_title,
    compute_dir_size,
    inspect_local_folder,
    normalize_title_key,
)
from .common import (
    assert_safe_library_child,
    compute_expires_at,
    extract_quality_tag,
    jellyfin_subdir,
    library_subdir,
    parse_iso,
    scan_local_folders,
    titles_fuzzy_match,
    validate_folder_name,
    validate_remote_path,
)

if TYPE_CHECKING:
    from ..rotator_service import RotatorService

logger = logging.getLogger("drivearr.service")


class CatalogService:
    """Catalog browsing, local library scanning, adoption, metadata enrichment, and remote folder ops."""

    def __init__(self, coordinator: RotatorService) -> None:
        self._c = coordinator

    def purge_mismatched_metadata(
        self,
        *,
        remote_by_type: dict[str, list[dict[str, Any]]] | None = None,
        local_by_type: dict[str, list[dict[str, str]]] | None = None,
    ) -> None:
        """Delete cached metadata rows/posters whose media_type disagrees with current folder location."""
        rows = self._c.db.list_all_media_metadata()
        if not rows:
            return

        active_rot_keys = {
            make_cache_key(r["media_type"], r["folder_name"])
            for r in self._c.db.list_rotations(("queued", "importing", "active", "removing"))
        }
        has_all_remote = bool(remote_by_type and set(MEDIA_TYPE_MAP).issubset(remote_by_type.keys()))
        remote_names = (
            {mt: {it["folder_name"] for it in remote_by_type.get(mt, [])} for mt in MEDIA_TYPE_MAP}
            if has_all_remote and remote_by_type
            else {}
        )
        local_names = (
            {mt: {e["name"] for e in local_by_type.get(mt, [])} for mt in MEDIA_TYPE_MAP}
            if local_by_type
            else {}
        )

        stale_keys: list[str] = []
        for row in rows:
            mt = row.get("media_type")
            ckey = row["cache_key"]
            if mt not in MEDIA_TYPE_MAP:
                stale_keys.append(ckey)
                continue
            opp = "tv" if mt == "movie" else "movie"
            opp_remote_prefix = f"{settings.rclone_remote}/{MEDIA_TYPE_MAP[opp]['remote_subdir']}/"
            opp_local_prefix = f"{library_subdir(opp)}/"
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
            self._c.posters.purge_cache_entries(stale_keys)

    def metadata_lookup_maps(
        self,
    ) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
        rows = self._c.db.list_all_media_metadata()
        by_key = {r["cache_key"]: r for r in rows}
        by_remote = {r["remote_path"]: r for r in rows if r.get("remote_path")}
        by_local = {r["local_path"]: r for r in rows if r.get("local_path")}
        return by_key, by_remote, by_local

    def build_metadata_fields(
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

        jf_item = self._c.jellyfin.match_library_item(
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
        has_local_dir = bool(local_path and Path(local_path).is_dir())
        if jf_item and jf_item.get("Id"):
            jellyfin_item_id: str | None = str(jf_item["Id"])
        elif has_local_dir and not jf_items and meta and meta.get("jellyfin_item_id"):
            jellyfin_item_id = str(meta["jellyfin_item_id"])
        else:
            jellyfin_item_id = None

        cached_file = self._c.posters.resolve_cached_file(meta)
        has_jf_img = bool(jf_item and jf_item.get("ImageTags", {}).get("Primary"))
        effective_art_rel = artwork_rel or (meta.get("remote_artwork_rel") if meta else None)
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
        if needs_warm and cache_key not in self._c._warming_keys:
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

    def schedule_poster_warm(self, specs: list[dict[str, Any]]) -> None:
        fresh = [s for s in specs if s["cache_key"] not in self._c._warming_keys]
        if not fresh:
            return
        for s in fresh:
            self._c._warming_keys.add(s["cache_key"])

        async def _run() -> None:
            try:
                await asyncio.gather(
                    *(
                        self._c.posters.ensure_cached(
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
                    self._c._warming_keys.discard(s["cache_key"])

        self._c._spawn(_run())

    def enrich_rotation(
        self,
        row: dict[str, Any],
        *,
        jf_items: list[dict[str, Any]] | None = None,
        meta_maps: tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, dict[str, Any]]] | None = None,
    ) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        expires_dt = parse_iso(row.get("expires_at"))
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
            maps = meta_maps or self.metadata_lookup_maps()
            meta_fields, _ = self.build_metadata_fields(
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

    @staticmethod
    def enrich_export(row: dict[str, Any]) -> dict[str, Any]:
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
                asyncio.gather(*(self._c.rclone.list_category(mt, force_refresh=force_refresh) for mt in types)),
                self._c.jellyfin.get_library_index(force_refresh=force_refresh),
            )
            for mt, items in zip(types, fetched):
                remote_by_type[mt] = items
        else:
            jf_items = await self._c.jellyfin.get_library_index(force_refresh=force_refresh)

        local_by_type = await asyncio.to_thread(
            lambda: {mt: scan_local_folders(mt) for mt in MEDIA_TYPE_MAP}
        )
        await self._c.db.arun(
            self.purge_mismatched_metadata,
            remote_by_type=remote_by_type,
            local_by_type=local_by_type,
        )

        meta_maps = await self._c.db.arun(self.metadata_lookup_maps)
        active_rotations = await self._c.db.arun(
            self._c.db.list_rotations, ("queued", "importing", "active", "removing")
        )
        rot_by_local = await asyncio.to_thread(
            lambda: {
                r["local_path"]: self.enrich_rotation(r, jf_items=jf_items, meta_maps=meta_maps)
                for r in active_rotations
            }
        )

        all_exports = await self._c.db.arun(self._c.db.list_exports)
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
                    if titles_fuzzy_match(entry, r):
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
                jf_path = f"{jellyfin_subdir(mt)}/{fname}"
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
                meta_fields, warm_spec = self.build_metadata_fields(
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
            self.schedule_poster_warm(warm_specs)
        results.sort(key=lambda x: x["display_title"].lower())
        return results

    def catalog_lookup_context(
        self, jf_items: list[dict[str, Any]]
    ) -> tuple[
        tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, dict[str, Any]]],
        dict[str, dict[str, Any]],
        dict[str, dict[str, Any]],
    ]:
        meta_maps = self.metadata_lookup_maps()
        active_rows = self._c.db.list_rotations(("queued", "importing", "active", "removing"))
        by_local_path = {
            r["local_path"]: self.enrich_rotation(r, jf_items=jf_items, meta_maps=meta_maps)
            for r in active_rows
        }
        by_remote_path = {r["remote_path"]: v for r, v in zip(active_rows, by_local_path.values())}
        return meta_maps, by_local_path, by_remote_path

    def build_catalog_item_record(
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

        expected_local_path = str(library_subdir(mt) / folder_name)
        rotation = by_local_path.get(expected_local_path) or by_remote_path.get(item["remote_path"])
        exact_local = next((e for e in local_entries if e["name"] == folder_name), None)

        similar_locals: list[str] = []
        if not rotation and not exact_local:
            for e in local_entries:
                if str(library_subdir(mt) / e["name"]) in by_local_path:
                    continue
                if titles_fuzzy_match(item, e):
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
        jf_paths = [f"{jellyfin_subdir(mt)}/{folder_name}"]
        for mf in matched_folders:
            jf_paths.append(f"{jellyfin_subdir(mt)}/{mf}")

        resolved_local_for_art = (
            exact_local["path"]
            if exact_local
            else (str(library_subdir(mt) / matched_folders[0]) if matched_folders else None)
        )
        meta_fields, warm_spec = self.build_metadata_fields(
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
        norm_title = (
            normalize_title_key(
                meta_fields["metadata_title"] or item["display_title"],
                strip_year=True,
            )
            or item.get("norm_key_noyear")
            or ""
        )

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
            remote_coro = self._c.rclone.list_all_categories(force_refresh=force_refresh)
        elif media_type in MEDIA_TYPE_MAP:
            remote_coro = self._c.rclone.list_category(media_type, force_refresh=force_refresh)
        else:
            raise ValueError(f"Unsupported media_type: {media_type}")

        remote_items, jf_items = await asyncio.gather(
            remote_coro,
            self._c.jellyfin.get_library_index(force_refresh=force_refresh),
        )

        local_by_type = await asyncio.to_thread(
            lambda: {mt: scan_local_folders(mt) for mt in MEDIA_TYPE_MAP}
        )
        remote_by_type_for_purge: dict[str, list[dict[str, Any]]] | None = None
        if not settings.rclone_remote:
            return []
        if media_type == "all":
            remote_by_type_for_purge = {
                mt: [it for it in remote_items if it["media_type"] == mt]
                for mt in MEDIA_TYPE_MAP
            }
        await self._c.db.arun(
            self.purge_mismatched_metadata,
            remote_by_type=remote_by_type_for_purge,
            local_by_type=local_by_type,
        )

        meta_maps, by_local_path, by_remote_path = await self._c.db.arun(
            self.catalog_lookup_context, jf_items
        )

        q_lower = query.strip().lower()
        built_items = await asyncio.to_thread(
            lambda: [
                self.build_catalog_item_record(
                    item,
                    by_local_path=by_local_path,
                    by_remote_path=by_remote_path,
                    local_entries=local_by_type[item["media_type"]],
                    jf_items=jf_items,
                    meta_maps=meta_maps,
                )
                for item in remote_items
            ]
        )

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
        warm_specs: list[dict[str, Any]] = []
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
            self.schedule_poster_warm(warm_specs)
        return results

    async def rename_catalog_folder(
        self,
        *,
        media_type: str,
        old_folder_name: str,
        new_folder_name: str,
    ) -> dict[str, Any]:
        if media_type not in MEDIA_TYPE_MAP:
            raise ValueError(f"Unsupported media_type: {media_type}")
        old_name = validate_folder_name(old_folder_name, "old_folder_name")
        new_name = validate_folder_name(new_folder_name, "new_folder_name")
        if old_name == new_name:
            raise ValueError("New folder name is the same as the current name")

        subdir = MEDIA_TYPE_MAP[media_type]["remote_subdir"]
        old_remote_path = validate_remote_path(
            f"{settings.rclone_remote}/{subdir}/{old_name}", media_type
        )
        new_remote_path = validate_remote_path(
            f"{settings.rclone_remote}/{subdir}/{new_name}", media_type
        )

        active_rots = await self._c.db.arun(
            self._c.db.list_rotations, ("queued", "importing", "removing")
        )
        for rot in active_rots:
            if rot["remote_path"] in (old_remote_path, new_remote_path):
                raise ValueError(f"Cannot rename while rotation job '{rot['folder_name']}' is {rot['status']}")
        active_exps = await self._c.db.arun(self._c.db.list_exports, ("queued", "exporting"))
        for exp in active_exps:
            if exp["remote_path"] in (old_remote_path, new_remote_path):
                raise ValueError(f"Cannot rename while export job '{exp['folder_name']}' is {exp['status']}")

        existing_items = await self._c.rclone.list_category(media_type, force_refresh=True)
        source_entry = next((it for it in existing_items if it["folder_name"] == old_name), None)
        if not source_entry:
            raise ValueError(f"Source Drive folder '{old_name}' not found")
        if any(it["folder_name"] == new_name for it in existing_items):
            raise ValueError(f"A Drive folder named '{new_name}' already exists")

        try:
            await self._c.rclone.rename_folder(old_remote_path, new_remote_path)
        except Exception as exc:
            self._c._log("error", "rename", f"Drive rename failed: {old_name}", str(exc))
            raise
        updated_counts = await self._c.db.arun(
            self._c.db.rename_remote_references,
            old_remote_path=old_remote_path,
            new_remote_path=new_remote_path,
            new_folder_name=new_name,
            old_cache_key=make_cache_key(media_type, old_name),
            new_cache_key=make_cache_key(media_type, new_name),
        )
        await self._c.rclone.patch_cached_rename(media_type, old_name, new_name, new_remote_path)

        patched_remote = {
            **source_entry,
            "folder_name": new_name,
            "display_title": clean_display_title(new_name),
            "norm_key": normalize_title_key(new_name, strip_year=False),
            "norm_key_noyear": normalize_title_key(new_name, strip_year=True),
            "remote_path": new_remote_path,
        }
        jf_items = await self._c.jellyfin.get_library_index(force_refresh=False)
        meta_maps, by_local_path, by_remote_path = await self._c.db.arun(
            self.catalog_lookup_context, jf_items
        )
        local_entries = await asyncio.to_thread(scan_local_folders, media_type)
        rec = await asyncio.to_thread(
            self.build_catalog_item_record,
            patched_remote,
            by_local_path=by_local_path,
            by_remote_path=by_remote_path,
            local_entries=local_entries,
            jf_items=jf_items,
            meta_maps=meta_maps,
        )
        updated_entry = rec["entry"]
        updated_entry.pop("raw_display_title", None)
        if rec["warm_spec"]:
            self.schedule_poster_warm([rec["warm_spec"]])

        self._c._log("info", "rename", f"Renamed Drive folder: {old_name}", f"-> {new_name}")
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
        cleaned_name = validate_folder_name(folder_name, "folder_name")
        subdir = MEDIA_TYPE_MAP[media_type]["remote_subdir"]
        remote_path = validate_remote_path(
            f"{settings.rclone_remote}/{subdir}/{cleaned_name}",
            media_type,
        )
        self._c.rclone.validate_remote_child_path(remote_path)

        active_rots = await self._c.db.arun(
            self._c.db.list_rotations, ("queued", "importing", "active", "removing")
        )
        for rot in active_rots:
            if rot["remote_path"] == remote_path:
                raise ValueError(
                    f"Cannot delete '{cleaned_name}': active rotation '{rot['folder_name']}' ({rot['status']}) points to this remote folder"
                )
        active_exps = await self._c.db.arun(self._c.db.list_exports, ("queued", "exporting"))
        for exp in active_exps:
            if exp["remote_path"] == remote_path:
                raise ValueError(
                    f"Cannot delete '{cleaned_name}': export job '{exp['folder_name']}' is currently {exp['status']}"
                )

        existing_items = await self._c.rclone.list_category(media_type, force_refresh=True)
        target = next((it for it in existing_items if it["folder_name"] == cleaned_name), None)
        if not target:
            raise ValueError(f"Drive folder '{cleaned_name}' not found")

        try:
            await self._c.rclone.delete_remote_folder(remote_path)
        except Exception as exc:
            self._c._log("error", "removal", f"Drive delete failed: {cleaned_name}", str(exc))
            raise

        cleaned_rows = await self._c.db.arun(
            self._c.db.cleanup_purged_remote,
            remote_path=remote_path,
            cache_key=make_cache_key(media_type, cleaned_name),
            delete_inactive_rotations=False,
        )
        await self._c.rclone.patch_cached_delete(media_type, cleaned_name)
        size_gib = float(target.get("size_bytes", 0)) / (1024 ** 3)
        self._c._log(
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
        cleaned_name = validate_folder_name(folder_name, "folder_name")
        local_candidate = library_subdir(media_type) / cleaned_name
        local_path = local_candidate if local_candidate.is_dir() else None

        opp_type = "tv" if media_type == "movie" else "movie"
        opp_key = make_cache_key(opp_type, cleaned_name)
        opp_local = library_subdir(opp_type) / cleaned_name
        active_rots = await self._c.db.arun(
            self._c.db.list_rotations, ("queued", "importing", "active", "removing")
        )
        opp_active = any(
            make_cache_key(r["media_type"], r["folder_name"]) == opp_key
            for r in active_rots
        )
        if not opp_local.is_dir() and not opp_active:
            opp_remote_items = (
                await self._c.rclone.list_category(opp_type, force_refresh=False)
                if settings.rclone_remote
                else []
            )
            if not any(it["folder_name"] == cleaned_name for it in opp_remote_items):
                await self._c.db.arun(self._c.posters.purge_cache_entry, opp_key)

        remote_items = (
            await self._c.rclone.list_category(media_type, force_refresh=False)
            if settings.rclone_remote
            else []
        )
        remote_entry = next((it for it in remote_items if it["folder_name"] == cleaned_name), None)
        artwork_rel = remote_entry.get("artwork_rel") if remote_entry else None
        effective_remote = remote_entry["remote_path"] if remote_entry else None

        jf_paths = [f"{jellyfin_subdir(media_type)}/{cleaned_name}"]
        prefetched_jf = None
        if jf_items is not None:
            prefetched_jf = self._c.jellyfin.match_library_item(
                jf_items,
                jellyfin_paths=jf_paths,
                media_type=media_type,
                folder_name=cleaned_name,
            )
        refreshed = await self._c.posters.refresh_metadata(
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
        cached_file = self._c.posters.resolve_cached_file(refreshed)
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
        self._c._log(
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
        jf_items = await self._c.jellyfin.get_library_index(force_refresh=True)
        targets: list[tuple[str, str]] = []
        seen_targets: set[tuple[str, str]] = set()
        for mt in types:
            local_entries = await asyncio.to_thread(scan_local_folders, mt)
            for entry in local_entries:
                pair = (mt, entry["name"])
                if pair not in seen_targets:
                    seen_targets.add(pair)
                    targets.append(pair)
            remote_items = (
                await self._c.rclone.list_category(mt, force_refresh=False)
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
        self._c._log(
            "info",
            "jellyfin",
            f"Refreshed all metadata: {count} items",
            f"media_type={media_type}",
        )
        return count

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
        cleaned_remote = validate_remote_path(remote_path, media_type)
        if "/" in local_folder_name or local_folder_name in {"", ".", ".."}:
            raise ValueError("Invalid local_folder_name")
        local_path = library_subdir(media_type) / local_folder_name
        assert_safe_library_child(local_path, media_type)

        if not local_path.is_dir():
            raise ValueError(f"Local folder '{local_path}' does not exist")
        if await self._c.db.arun(self._c.db.get_active_by_local_path, str(local_path)):
            raise ValueError(f"'{local_folder_name}' is already managed by Drivearr")

        ok, msg = await self._c.rclone.verify_local_backed_up_on_remote(local_path, cleaned_remote)
        if not ok:
            raise ValueError(f"Cannot adopt: {msg}")

        size_bytes = await asyncio.to_thread(compute_dir_size, local_path)
        resolved_expires = compute_expires_at(ttl_days=ttl_days, expires_at=expires_at, pinned=pinned)
        jellyfin_path = f"{jellyfin_subdir(media_type)}/{local_folder_name}"

        row = await self._c.db.arun(
            self._c.db.create_rotation,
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
        await self._c.sync_leaving_soon()
        latest = await self._c.db.arun(self._c.db.get_rotation, row["id"]) or row
        return await asyncio.to_thread(self.enrich_rotation, latest)
