from __future__ import annotations

import asyncio
import logging
import shutil
from pathlib import Path
from typing import Any

from .config import settings
from .db import Database
from .jellyfin_client import JellyfinClient
from .notifier import send_notification
from .poster_service import PosterService
from .rclone_client import RcloneClient
from .services import CatalogService, ExpiryService, ExportService, ImportService, StreamService
from .services.common import (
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

logger = logging.getLogger("drivearr.service")

_titles_fuzzy_match = titles_fuzzy_match
_parse_iso = parse_iso

__all__ = [
    "RotatorService",
    "compute_expires_at",
    "extract_quality_tag",
    "settings",
]


class RotatorService:
    """Thin coordinator delegating catalog, import, export, and expiry orchestration to focused services."""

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

        self.catalog = CatalogService(self)
        self.imports = ImportService(self)
        self.exports = ExportService(self)
        self.expiry = ExpiryService(self)
        self.stream = StreamService(self)

    def _log(self, level: str, event_type: str, title: str, details: str = "") -> None:
        try:
            self.db.log_activity(level=level, event_type=event_type, title=title, details=details)
        except Exception as exc:
            logger.debug("Activity log write failed: %s", exc)

    def _notify(self, title: str, message: str, priority: str = "default") -> None:
        self._spawn(send_notification(title, message, priority=priority))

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
    def _rmtree(path: Path) -> None:
        shutil.rmtree(path)

    @staticmethod
    def _get_free_disk_bytes() -> int:
        target = settings.local_library_root if settings.local_library_root.exists() else Path("/")
        return shutil.disk_usage(target).free

    @staticmethod
    def _library_subdir(media_type: str) -> Path:
        return library_subdir(media_type)

    @staticmethod
    def _jellyfin_subdir(media_type: str) -> str:
        return jellyfin_subdir(media_type)

    @staticmethod
    def _assert_safe_library_child(local_path: Path, media_type: str) -> Path:
        return assert_safe_library_child(local_path, media_type)

    @staticmethod
    def _validate_remote_path(remote_path: str, media_type: str) -> str:
        return validate_remote_path(remote_path, media_type)

    @staticmethod
    def _validate_folder_name(name: str, label: str = "folder name") -> str:
        return validate_folder_name(name, label)

    @staticmethod
    def _scan_local_folders(media_type: str) -> list[dict[str, str]]:
        return scan_local_folders(media_type)

    # --- Catalog & Metadata ---

    def _metadata_lookup_maps(
        self,
    ) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
        return self.catalog.metadata_lookup_maps()

    def enrich_rotation(
        self,
        row: dict[str, Any],
        *,
        jf_items: list[dict[str, Any]] | None = None,
        meta_maps: tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, dict[str, Any]]] | None = None,
    ) -> dict[str, Any]:
        return self.catalog.enrich_rotation(row, jf_items=jf_items, meta_maps=meta_maps)

    def enrich_export(self, row: dict[str, Any]) -> dict[str, Any]:
        return self.catalog.enrich_export(row)

    async def get_local_library(
        self,
        *,
        media_type: str = "all",
        query: str = "",
        force_refresh: bool = False,
    ) -> list[dict[str, Any]]:
        return await self.catalog.get_local_library(
            media_type=media_type,
            query=query,
            force_refresh=force_refresh,
        )

    async def get_catalog(
        self,
        *,
        media_type: str = "all",
        query: str = "",
        force_refresh: bool = False,
    ) -> list[dict[str, Any]]:
        return await self.catalog.get_catalog(
            media_type=media_type,
            query=query,
            force_refresh=force_refresh,
        )

    async def rename_catalog_folder(
        self,
        *,
        media_type: str,
        old_folder_name: str,
        new_folder_name: str,
    ) -> dict[str, Any]:
        return await self.catalog.rename_catalog_folder(
            media_type=media_type,
            old_folder_name=old_folder_name,
            new_folder_name=new_folder_name,
        )

    async def delete_catalog_folder(
        self,
        *,
        media_type: str,
        folder_name: str,
    ) -> dict[str, Any]:
        return await self.catalog.delete_catalog_folder(
            media_type=media_type,
            folder_name=folder_name,
        )

    async def refresh_item_metadata(
        self,
        *,
        media_type: str,
        folder_name: str,
        title: str | None = None,
        year: int | None = None,
        jf_items: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        return await self.catalog.refresh_item_metadata(
            media_type=media_type,
            folder_name=folder_name,
            title=title,
            year=year,
            jf_items=jf_items,
        )

    async def refresh_all_metadata(self, media_type: str = "all") -> int:
        return await self.catalog.refresh_all_metadata(media_type=media_type)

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
        return await self.catalog.adopt_existing(
            remote_path=remote_path,
            media_type=media_type,
            local_folder_name=local_folder_name,
            title=title,
            ttl_days=ttl_days,
            expires_at=expires_at,
            pinned=pinned,
        )

    # --- Imports & Job Control ---

    def _reserved_import_bytes(self, *, exclude_rotation_id: int | None = None) -> int:
        return self.imports.reserved_import_bytes(exclude_rotation_id=exclude_rotation_id)

    def _check_import_disk_space(
        self,
        folder_name: str,
        expected_total: int,
        *,
        exclude_rotation_id: int | None = None,
    ) -> None:
        self.imports.check_import_disk_space(
            folder_name,
            expected_total,
            exclude_rotation_id=exclude_rotation_id,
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
        return await self.imports.start_import(
            remote_path=remote_path,
            media_type=media_type,
            title=title,
            ttl_days=ttl_days,
            expires_at=expires_at,
            pinned=pinned,
        )

    async def _run_import_task(
        self,
        rotation_id: int,
        remote_path: str,
        local_path: Path,
        *,
        expect_video: bool = True,
    ) -> None:
        await self.imports.run_import_task(
            rotation_id,
            remote_path,
            local_path,
            expect_video=expect_video,
        )

    async def cancel_job(self, job_id: str, kind: str | None = None) -> dict[str, Any]:
        return await self.imports.cancel_job(job_id, kind=kind)

    async def retry_job(self, job_id: str, kind: str | None = None) -> dict[str, Any]:
        return await self.imports.retry_job(job_id, kind=kind)

    # --- Exports ---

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
        allow_remote_video_mismatch: bool = False,
    ) -> dict[str, Any]:
        return await self.exports.start_export(
            local_folder_name=local_folder_name,
            media_type=media_type,
            post_action=post_action,
            ttl_days=ttl_days,
            expires_at=expires_at,
            pinned=pinned,
            conflict_mode=conflict_mode,
            target_drive_folder=target_drive_folder,
            replace_remote_folder=replace_remote_folder,
            allow_remote_video_mismatch=allow_remote_video_mismatch,
        )

    # --- Expiry, Eviction & Leaving Soon ---

    async def extend_rotation(
        self,
        rotation_id: int,
        *,
        days: int | None = None,
        expires_at: str | None = None,
    ) -> dict[str, Any]:
        return await self.expiry.extend_rotation(rotation_id, days=days, expires_at=expires_at)

    async def set_expiry(
        self,
        rotation_id: int,
        *,
        days_left: float | None = None,
        expires_at: str | None = None,
    ) -> dict[str, Any]:
        return await self.expiry.set_expiry(rotation_id, days_left=days_left, expires_at=expires_at)

    async def set_pinned(self, rotation_id: int, pinned: bool) -> dict[str, Any]:
        return await self.expiry.set_pinned(rotation_id, pinned)

    async def remove_rotation(self, rotation_id: int, *, is_auto: bool = False) -> dict[str, Any]:
        return await self.expiry.remove_rotation(rotation_id, is_auto=is_auto)

    async def unmanage_rotation(self, rotation_id: int) -> dict[str, Any]:
        return await self.expiry.unmanage_rotation(rotation_id)

    async def sync_leaving_soon(self) -> dict[str, Any]:
        return await self.expiry.sync_leaving_soon()

    async def shorten_watched_rotations(
        self,
        jf_items: list[dict[str, Any]] | None = None,
    ) -> list[int]:
        return await self.expiry.shorten_watched_rotations(jf_items=jf_items)

    async def evict_for_low_disk(self) -> tuple[list[int], list[dict[str, Any]]]:
        return await self.expiry.evict_for_low_disk()

    async def run_expiry_cycle(self) -> dict[str, Any]:
        return await self.expiry.run_expiry_cycle()
