from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..config import MEDIA_TYPE_MAP, settings
from ..db import utc_now_iso
from ..poster_service import make_cache_key
from ..rclone_client import (
    JobCancelledError,
    clean_display_title,
    inspect_local_folder,
)
from .common import (
    assert_safe_library_child,
    compute_expires_at,
    jellyfin_subdir,
    library_subdir,
    validate_folder_name,
    validate_remote_path,
)

if TYPE_CHECKING:
    from ..rotator_service import RotatorService

logger = logging.getLogger("drivearr.service")


class RemoteVideoMismatchError(ValueError):
    """Raised when manual link+delete encounters differing remote video files and confirmation is required."""

    def __init__(
        self,
        detail: str,
        *,
        local_videos: list[dict[str, Any]],
        remote_videos: list[dict[str, Any]],
    ) -> None:
        super().__init__(detail)
        self.detail = detail
        self.local_videos = local_videos
        self.remote_videos = remote_videos


class ExportService:
    """Export conflict resolution, rclone upload orchestration, parity verification, and post-upload actions."""

    def __init__(self, coordinator: RotatorService) -> None:
        self._c = coordinator

    @staticmethod
    def resolve_target_drive_folder_name(raw_target: str, media_type: str) -> str:
        raw = (raw_target or "").strip().rstrip("/")
        if not raw:
            raise ValueError("target_drive_folder cannot be empty")
        remote_subdir = MEDIA_TYPE_MAP[media_type]["remote_subdir"]
        prefix = f"{settings.rclone_remote}/{remote_subdir}/"
        if settings.rclone_remote and raw.startswith(prefix):
            raw = raw[len(prefix) :]
        return validate_folder_name(raw, "target_drive_folder")

    async def link_existing_drive_export(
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
        allow_remote_video_mismatch: bool = False,
    ) -> dict[str, Any]:
        remote_subdir = MEDIA_TYPE_MAP[media_type]["remote_subdir"]
        link_folder_name = (
            self.resolve_target_drive_folder_name(target_drive_folder, media_type)
            if (target_drive_folder and target_drive_folder.strip())
            else local_folder_name
        )
        remote_path = validate_remote_path(
            f"{settings.rclone_remote}/{remote_subdir}/{link_folder_name}",
            media_type,
        )
        self._c.rclone.validate_remote_child_path(remote_path)

        verified_ok = True
        if post_action == "delete_local":
            try:
                ok, verify_msg = await self._c.rclone.verify_local_backed_up_on_remote(resolved_local, remote_path)
            except Exception as exc:
                raise ValueError(f"Drive verification failed (local copy preserved): {exc}") from exc
            if not ok:
                verified_ok = False
                try:
                    local_videos, remote_videos = await self._c.rclone.collect_video_comparison(
                        resolved_local, remote_path
                    )
                except Exception as exc:
                    raise ValueError(f"Drive verification failed (local copy preserved): {exc}") from exc
                if not remote_videos:
                    raise ValueError(
                        f"Drive verification failed (local copy preserved): no non-empty video files found on remote '{remote_path}'"
                    )
                if not allow_remote_video_mismatch:
                    raise RemoteVideoMismatchError(
                        f"Drive verification failed (local copy preserved): {verify_msg}",
                        local_videos=local_videos,
                        remote_videos=remote_videos,
                    )
        else:
            try:
                remote_files = await self._c.rclone.list_remote_files(remote_path)
            except Exception as exc:
                raise ValueError(f"Drive folder verification failed for '{link_folder_name}': {exc}") from exc
            if not remote_files:
                raise ValueError(f"No non-empty files found on remote '{remote_path}'")

        now_iso = utc_now_iso()
        local_str = str(resolved_local) if post_action != "delete_local" else None
        await self._c.db.arun(
            self._c.db.upsert_media_metadata,
            cache_key=make_cache_key(media_type, link_folder_name),
            media_type=media_type,
            folder_name=link_folder_name,
            local_path=local_str,
            remote_path=remote_path,
        )
        if link_folder_name != local_folder_name:
            await self._c.db.arun(
                self._c.db.upsert_media_metadata,
                cache_key=make_cache_key(media_type, local_folder_name),
                media_type=media_type,
                folder_name=local_folder_name,
                local_path=local_str,
                remote_path=remote_path,
            )

        if post_action == "keep_rotation":
            existing_rot = await self._c.db.arun(self._c.db.get_active_by_local_path, str(resolved_local))
            if existing_rot:
                await self._c.db.arun(
                    self._c.db.update_rotation,
                    existing_rot["id"],
                    remote_path=remote_path,
                    expires_at=resolved_expires,
                    pinned=1 if pinned else 0,
                    size_bytes=summary["total_bytes"],
                    last_error=None,
                )
            else:
                await self._c.db.arun(
                    self._c.db.create_rotation,
                    media_type=media_type,
                    title=clean_display_title(local_folder_name),
                    folder_name=local_folder_name,
                    remote_path=remote_path,
                    local_path=str(resolved_local),
                    jellyfin_path=f"{jellyfin_subdir(media_type)}/{local_folder_name}",
                    expires_at=resolved_expires,
                    pinned=pinned,
                    status="active",
                    size_bytes=summary["total_bytes"],
                    adopted=True,
                    progress_text=f"Linked existing Drive copy ({link_folder_name})",
                )
            await self._c.sync_leaving_soon()
            done_label = f"Linked existing Drive copy ({link_folder_name}) · Kept in rotation"
        elif post_action == "delete_local":
            await self._c.posters.snapshot_before_delete(
                media_type=media_type,
                folder_name=local_folder_name,
                local_path=resolved_local,
                remote_path=remote_path,
                jellyfin_path=f"{jellyfin_subdir(media_type)}/{local_folder_name}",
            )
            if resolved_local.exists():
                await asyncio.to_thread(self._c._rmtree, resolved_local)
            existing_rot = await self._c.db.arun(self._c.db.get_active_by_local_path, str(resolved_local))
            if existing_rot:
                await self._c.db.arun(
                    self._c.db.update_rotation,
                    existing_rot["id"],
                    status="removed",
                    removed_at=now_iso,
                    progress_text="Linked existing Drive copy & deleted locally",
                    last_error=None,
                )
                await self._c.sync_leaving_soon()
            await self._c.jellyfin.refresh_library()
            done_label = (
                f"Verified existing Drive copy ({link_folder_name}) · Deleted locally"
                if verified_ok
                else f"Kept existing Drive copy ({link_folder_name}) · Deleted locally (video mismatch confirmed)"
            )
        else:
            done_label = f"Linked existing Drive copy ({link_folder_name}) (kept local)"

        row = await self._c.db.arun(
            self._c.db.create_export,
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
        completed = await self._c.db.arun(
            self._c.db.update_export,
            row["id"],
            verified_remote=1 if verified_ok else 0,
            completed_at=now_iso,
            last_error=None,
        ) or row
        title = clean_display_title(local_folder_name)
        self._c._log("success", "export", f"Linked existing Drive copy: {title}", f"{remote_path} · {done_label}")
        return self._c.catalog.enrich_export(completed)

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
        if media_type not in MEDIA_TYPE_MAP:
            raise ValueError(f"Unsupported media_type: {media_type}")
        if post_action not in {"keep_local", "keep_rotation", "delete_local"}:
            raise ValueError(f"Unsupported post_action: {post_action}")
        if conflict_mode not in {"separate", "replace", "link"}:
            raise ValueError(f"Unsupported conflict_mode: {conflict_mode}")
        if "/" in local_folder_name or local_folder_name in {"", ".", ".."}:
            raise ValueError("Invalid local_folder_name")

        local_path = library_subdir(media_type) / local_folder_name
        resolved_local = assert_safe_library_child(local_path, media_type)
        if not resolved_local.is_dir():
            raise ValueError(f"Local folder '{resolved_local}' does not exist")

        if await self._c.db.arun(self._c.db.get_active_export_by_local_path, str(resolved_local)):
            raise ValueError(f"'{local_folder_name}' is already being exported")
        active_rot = await self._c.db.arun(self._c.db.get_active_by_local_path, str(resolved_local))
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
            return await self.link_existing_drive_export(
                local_folder_name=local_folder_name,
                resolved_local=resolved_local,
                media_type=media_type,
                post_action=post_action,
                resolved_expires=resolved_expires,
                pinned=pinned,
                target_drive_folder=target_drive_folder or replace_remote_folder,
                summary=summary,
                allow_remote_video_mismatch=allow_remote_video_mismatch,
            )

        remote_subdir = MEDIA_TYPE_MAP[media_type]["remote_subdir"]
        clean_replace: str | None = None
        replace_candidate_raw = (target_drive_folder or replace_remote_folder or "").strip()
        if effective_mode == "replace" and replace_candidate_raw:
            candidate = self.resolve_target_drive_folder_name(replace_candidate_raw, media_type)
            if candidate != local_folder_name:
                replace_remote_path = validate_remote_path(
                    f"{settings.rclone_remote}/{remote_subdir}/{candidate}",
                    media_type,
                )
                self._c.rclone.validate_remote_child_path(replace_remote_path)
                active_rots = await self._c.db.arun(
                    self._c.db.list_rotations, ("queued", "importing", "active", "removing")
                )
                for rot in active_rots:
                    if rot["remote_path"] == replace_remote_path:
                        raise ValueError(
                            f"Cannot replace Drive folder '{candidate}': active rotation '{rot['folder_name']}' ({rot['status']}) currently points to it"
                        )
                active_exps = await self._c.db.arun(self._c.db.list_exports, ("queued", "exporting"))
                for exp in active_exps:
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

        row = await self._c.db.arun(
            self._c.db.create_export,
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
        self._c.rclone.clear_cancelled(export_key)
        replace_note = f", replacing '{clean_replace}'" if clean_replace else ""
        self._c._log("info", "export", f"Queued export: {row['title']}", f"{remote_path} ({post_action}{replace_note})")
        self._c._spawn(
            self.run_export_task(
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
        return self._c.catalog.enrich_export(row)

    async def run_export_task(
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
        progress_cb = self._c.imports.make_progress_cb(self._c.db.update_export, export_id)

        async def _mark_started() -> None:
            await self._c.db.arun(
                self._c.db.update_export,
                export_id,
                status="exporting",
                progress_text="Starting rclone upload...",
                last_error=None,
            )

        try:
            await self._c.rclone.export_folder(
                local_path,
                remote_path,
                progress_cb=progress_cb,
                job_id=export_key,
                on_started=_mark_started,
            )
            if self._c.rclone.is_cancelled(export_key):
                raise JobCancelledError("Cancelled by user")
            await self._c.db.arun(
                self._c.db.update_export, export_id, progress_text="Verifying upload on Drive..."
            )

            ok, verify_msg = await self._c.rclone.verify_all_local_files_on_remote(local_path, remote_path)
            if not ok:
                err_msg = f"Post-export verification failed (local copy preserved): {verify_msg}"
                await self._c.db.arun(
                    self._c.db.update_export,
                    export_id,
                    status="failed",
                    verified_remote=0,
                    progress_text="Verification failed",
                    progress_json=None,
                    last_error=err_msg,
                )
                self._c._notify(
                    f"Export Failed: {local_path.name}",
                    f"{local_path.name}: {err_msg[:300]}",
                    priority="high",
                )
                self._c._log("error", "export", f"Export failed: {local_path.name}", err_msg)
                return

            await self._c.rclone.invalidate_cache(media_type)
            now_iso = utc_now_iso()
            summary = await asyncio.to_thread(inspect_local_folder, local_path)

            replaced_note = ""
            if replace_remote_folder and replace_remote_folder != local_path.name:
                remote_subdir = MEDIA_TYPE_MAP[media_type]["remote_subdir"]
                old_remote_path = f"{settings.rclone_remote}/{remote_subdir}/{replace_remote_folder}"
                await self._c.db.arun(
                    self._c.db.update_export,
                    export_id,
                    progress_text=f"Purging replaced Drive folder '{replace_remote_folder}'...",
                )
                await self._c.rclone.delete_remote_folder(old_remote_path)
                await self._c.db.arun(
                    self._c.db.cleanup_purged_remote,
                    remote_path=old_remote_path,
                    cache_key=make_cache_key(media_type, replace_remote_folder),
                    delete_inactive_rotations=True,
                )
                await self._c.rclone.invalidate_cache(media_type)
                self._c._log(
                    "info",
                    "export",
                    f"Replaced Drive folder: {replace_remote_folder}",
                    f"Uploaded & verified '{local_path.name}', then purged '{old_remote_path}'",
                )
                replaced_note = f" · Replaced '{replace_remote_folder}'"

            if post_action == "keep_rotation":
                existing_rot = await self._c.db.arun(self._c.db.get_active_by_local_path, str(local_path))
                if existing_rot:
                    await self._c.db.arun(
                        self._c.db.update_rotation,
                        existing_rot["id"],
                        remote_path=remote_path,
                        expires_at=expires_at,
                        pinned=1 if pinned else 0,
                        size_bytes=summary["total_bytes"],
                        last_error=None,
                    )
                else:
                    await self._c.db.arun(
                        self._c.db.create_rotation,
                        media_type=media_type,
                        title=clean_display_title(local_path.name),
                        folder_name=local_path.name,
                        remote_path=remote_path,
                        local_path=str(local_path),
                        jellyfin_path=f"{jellyfin_subdir(media_type)}/{local_path.name}",
                        expires_at=expires_at,
                        pinned=pinned,
                        status="active",
                        size_bytes=summary["total_bytes"],
                        adopted=True,
                        progress_text="Exported & added to rotation",
                    )
                await self._c.sync_leaving_soon()
                done_label = "Verified on Drive · Kept in rotation"
            elif post_action == "delete_local":
                resolved = assert_safe_library_child(local_path, media_type)
                await self._c.posters.snapshot_before_delete(
                    media_type=media_type,
                    folder_name=local_path.name,
                    local_path=resolved,
                    remote_path=remote_path,
                    jellyfin_path=f"{jellyfin_subdir(media_type)}/{local_path.name}",
                )
                if resolved.exists():
                    await asyncio.to_thread(self._c._rmtree, resolved)
                existing_rot = await self._c.db.arun(self._c.db.get_active_by_local_path, str(resolved))
                if existing_rot:
                    await self._c.db.arun(
                        self._c.db.update_rotation,
                        existing_rot["id"],
                        status="removed",
                        removed_at=now_iso,
                        progress_text="Exported & deleted locally",
                        last_error=None,
                    )
                    await self._c.sync_leaving_soon()
                await self._c.jellyfin.refresh_library()
                done_label = "Verified on Drive · Deleted locally"
            else:
                done_label = "Verified on Drive (kept local)"
            if replaced_note:
                done_label = f"{done_label}{replaced_note}"

            await self._c.db.arun(
                self._c.db.update_export,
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
            self._c._notify(
                f"Export Completed: {title}",
                f"{title} ({size_gib:.2f} GiB) uploaded to Drive. Post-action: {done_label}.",
            )
            self._c._log("success", "export", f"Export completed: {title}", f"{size_gib:.2f} GiB · {done_label}")
        except (JobCancelledError, asyncio.CancelledError):
            logger.info("Export cancelled for %s (%s -> %s)", export_id, local_path, remote_path)
            await self._c.db.arun(
                self._c.db.update_export,
                export_id,
                status="cancelled",
                verified_remote=0,
                progress_text="Cancelled",
                progress_json=None,
                last_error=None,
            )
            self._c._log("warning", "export", f"Export cancelled: {local_path.name}", remote_path)
        except Exception as exc:
            logger.exception("Export failed for %s -> %s", local_path, remote_path)
            await self._c.db.arun(
                self._c.db.update_export,
                export_id,
                status="failed",
                verified_remote=0,
                progress_text="Failed",
                progress_json=None,
                last_error=str(exc),
            )
            title = clean_display_title(local_path.name)
            self._c._notify(
                f"Export Failed: {title}",
                f"{title}: {str(exc)[:300]}",
                priority="high",
            )
            self._c._log("error", "export", f"Export failed: {title}", str(exc))
