from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..config import settings
from ..rclone_client import (
    VIDEO_EXTENSIONS,
    JobCancelledError,
    clean_display_title,
    inspect_local_folder,
)
from .common import (
    assert_safe_library_child,
    compute_expires_at,
    jellyfin_subdir,
    library_subdir,
    validate_remote_path,
)

if TYPE_CHECKING:
    from ..rotator_service import RotatorService

logger = logging.getLogger("drivearr.service")


class ImportService:
    """Import queueing, disk-space reservation, transfer execution, and job cancel/retry."""

    def __init__(self, coordinator: RotatorService) -> None:
        self._c = coordinator

    def make_progress_cb(self, update_fn: Any, record_id: int) -> Any:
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
            await self._c.db.arun(
                update_fn,
                record_id,
                progress_text=text,
                progress_json=json.dumps(stats),
                size_bytes=stats.get("total_bytes") or 0,
            )

        return on_progress

    def reserved_import_bytes(self, *, exclude_rotation_id: int | None = None) -> int:
        """Compute remaining uncommitted bytes across queued and in-flight imports."""
        reserved = 0
        for row in self._c.db.list_rotations(("queued", "importing")):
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

    def check_import_disk_space(
        self,
        folder_name: str,
        expected_total: int,
        *,
        exclude_rotation_id: int | None = None,
    ) -> None:
        min_free_bytes = int(max(0.0, settings.min_free_disk_gib) * (1024 ** 3))
        if min_free_bytes <= 0:
            return
        free_bytes = self._c._get_free_disk_bytes()
        reserved_bytes = self.reserved_import_bytes(exclude_rotation_id=exclude_rotation_id)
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
        cleaned_remote = validate_remote_path(remote_path, media_type)
        folder_name = cleaned_remote.rsplit("/", 1)[-1]
        local_path = library_subdir(media_type) / folder_name
        assert_safe_library_child(local_path, media_type)

        if await self._c.db.arun(self._c.db.get_active_by_local_path, str(local_path)):
            raise ValueError(f"'{folder_name}' is already in active rotation or importing")
        if local_path.exists():
            raise ValueError(
                f"Local folder '{local_path}' already exists. Use 'Adopt into Rotation' instead of overwriting."
            )

        remote_files = await self._c.rclone.list_remote_files(cleaned_remote)
        if not remote_files:
            raise ValueError(f"No media files found in remote folder '{cleaned_remote}'")

        has_remote_video = any(
            Path(str(f.get("Name", ""))).suffix.lower() in VIDEO_EXTENSIONS
            for f in remote_files
        )
        expected_total = sum(int(f.get("Size", 0) or 0) for f in remote_files)
        await self._c.db.arun(self.check_import_disk_space, folder_name, expected_total)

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
        jellyfin_path = f"{jellyfin_subdir(media_type)}/{folder_name}"
        row = await self._c.db.arun(
            self._c.db.create_rotation,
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
        self._c.rclone.clear_cancelled(rot_key)
        self._c._log(
            "info",
            "import",
            f"Queued import: {row['title']}",
            f"{cleaned_remote} ({expected_total / (1024 ** 3):.2f} GiB)",
        )
        self._c._spawn(
            self._c._run_import_task(row["id"], cleaned_remote, local_path, expect_video=has_remote_video),
            job_key=rot_key,
        )
        return self._c.catalog.enrich_rotation(row)

    async def cleanup_partial_import(self, local_path: Path, media_type: str) -> None:
        try:
            resolved = assert_safe_library_child(local_path, media_type)
            if resolved.exists():
                await asyncio.to_thread(self._c._rmtree, resolved)
        except Exception as exc:
            logger.warning("Failed partial local cleanup for %s: %s", local_path, exc)

    async def run_import_task(
        self,
        rotation_id: int,
        remote_path: str,
        local_path: Path,
        *,
        expect_video: bool = True,
    ) -> None:
        rot_key = f"rotation:{rotation_id}"
        progress_cb = self.make_progress_cb(self._c.db.update_rotation, rotation_id)
        row = await self._c.db.arun(self._c.db.get_rotation, rotation_id)
        media_type = row["media_type"] if row else ("tv" if "/Shows/" in remote_path else "movie")

        async def _mark_started() -> None:
            await self._c.db.arun(
                self._c.db.update_rotation,
                rotation_id,
                status="importing",
                progress_text="Starting rclone copy...",
                last_error=None,
            )

        try:
            await self._c.rclone.copy_folder(
                remote_path,
                local_path,
                progress_cb=progress_cb,
                job_id=rot_key,
                on_started=_mark_started,
            )
            if self._c.rclone.is_cancelled(rot_key):
                raise JobCancelledError("Cancelled by user")
            inspection = await asyncio.to_thread(inspect_local_folder, local_path)
            size_bytes = inspection["total_bytes"]
            if expect_video and inspection["video_count"] == 0:
                err_msg = "rclone copy finished, but no video file was found on disk"
                await self._c.db.arun(
                    self._c.db.update_rotation,
                    rotation_id,
                    status="failed",
                    size_bytes=size_bytes,
                    progress_text="Failed",
                    progress_json=None,
                    last_error=err_msg,
                )
                title = row["title"] if row else clean_display_title(local_path.name)
                self._c._notify(
                    f"Import Failed: {title}",
                    f"{title}: {err_msg}",
                    priority="high",
                )
                self._c._log("error", "import", f"Import failed: {title}", err_msg)
                return

            progress_label = (
                "Verified locally" if inspection["verified_local"] else "Completed (no video file)"
            )
            await self._c.db.arun(
                self._c.db.update_rotation,
                rotation_id,
                status="active",
                size_bytes=size_bytes,
                progress_text=progress_label,
                progress_json=None,
                last_error=None,
            )
            title = row["title"] if row else clean_display_title(local_path.name)
            size_gib = size_bytes / (1024 ** 3)
            rot_note = "Pinned (no auto-expiry)" if (row and row.get("pinned")) else f"Kept in rotation ({progress_label})"
            self._c._notify(
                f"Import Completed: {title}",
                f"{title} ({size_gib:.2f} GiB) imported to local library. Post-action: {rot_note}.",
            )
            self._c._log("success", "import", f"Import completed: {title}", f"{size_gib:.2f} GiB · {rot_note}")
            await self._c.jellyfin.refresh_library()
            await self._c.sync_leaving_soon()
            self._c._spawn(self.delayed_leaving_soon_sync(25))
        except (JobCancelledError, asyncio.CancelledError):
            logger.info("Import cancelled for rotation %s (%s)", rotation_id, remote_path)
            await self.cleanup_partial_import(local_path, media_type)
            await self._c.db.arun(
                self._c.db.update_rotation,
                rotation_id,
                status="cancelled",
                progress_text="Cancelled",
                progress_json=None,
                last_error=None,
            )
            title = row["title"] if row else clean_display_title(local_path.name)
            self._c._log("warning", "import", f"Import cancelled: {title}", remote_path)
        except Exception as exc:
            logger.exception("Import failed for rotation %s (%s)", rotation_id, remote_path)
            await self._c.db.arun(
                self._c.db.update_rotation,
                rotation_id,
                status="failed",
                progress_text="Failed",
                last_error=str(exc),
            )
            title = row["title"] if row else clean_display_title(local_path.name)
            self._c._notify(
                f"Import Failed: {title}",
                f"{title}: {str(exc)[:300]}",
                priority="high",
            )
            self._c._log("error", "import", f"Import failed: {title}", str(exc))

    async def delayed_leaving_soon_sync(self, delay_seconds: int) -> None:
        await asyncio.sleep(delay_seconds)
        await self._c.sync_leaving_soon()
        jf_items = await self._c.jellyfin.get_library_index(force_refresh=True)
        active_rows = await self._c.db.arun(self._c.db.list_rotations, ("active",))
        for row in active_rows:
            await self._c.posters.ensure_cached(
                media_type=row["media_type"],
                folder_name=row["folder_name"],
                local_path=Path(row["local_path"]) if row.get("local_path") else None,
                remote_path=row.get("remote_path"),
                jellyfin_paths=[row["jellyfin_path"]] if row.get("jellyfin_path") else [],
                jf_item=self._c.jellyfin.match_library_item(
                    jf_items,
                    jellyfin_paths=[row["jellyfin_path"]] if row.get("jellyfin_path") else [],
                    media_type=row["media_type"],
                    folder_name=row["folder_name"],
                ),
            )

    def resolve_job(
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
            row = self._c.db.get_rotation(num_id)
            if not row:
                raise ValueError("Rotation job not found")
            return "rotation", row
        if parsed_kind == "export":
            row = self._c.db.get_export(num_id)
            if not row:
                raise ValueError("Export job not found")
            return "export", row

        rot_row = self._c.db.get_rotation(num_id)
        exp_row = self._c.db.get_export(num_id)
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
        resolved_kind, row = await self._c.db.arun(
            self.resolve_job,
            job_id,
            kind,
            preferred_statuses=("queued", "importing", "exporting"),
        )
        num_id = int(row["id"])
        job_key = f"{resolved_kind}:{num_id}"
        allowed = ("queued", "importing") if resolved_kind == "rotation" else ("queued", "exporting")
        if row["status"] not in allowed:
            raise ValueError(f"Job is '{row['status']}' and cannot be cancelled")

        had_proc = await self._c.rclone.terminate_job_process(job_key)
        task = self._c._job_tasks.get(job_key)
        if task and not task.done():
            if not had_proc:
                task.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=5.0)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass

        if resolved_kind == "rotation":
            latest = await self._c.db.arun(self._c.db.get_rotation, num_id)
            if latest and latest["status"] in ("queued", "importing"):
                await self.cleanup_partial_import(Path(latest["local_path"]), latest["media_type"])
                latest = await self._c.db.arun(
                    self._c.db.update_rotation,
                    num_id,
                    status="cancelled",
                    progress_text="Cancelled",
                    progress_json=None,
                    last_error=None,
                )
            item = self._c.catalog.enrich_rotation(latest or row)
        else:
            latest = await self._c.db.arun(self._c.db.get_export, num_id)
            if latest and latest["status"] in ("queued", "exporting"):
                latest = await self._c.db.arun(
                    self._c.db.update_export,
                    num_id,
                    status="cancelled",
                    verified_remote=0,
                    progress_text="Cancelled",
                    progress_json=None,
                    last_error=None,
                )
            item = self._c.catalog.enrich_export(latest or row)

        return {"kind": resolved_kind, "job_id": job_key, "item": item}

    async def retry_job(self, job_id: str, kind: str | None = None) -> dict[str, Any]:
        resolved_kind, row = await self._c.db.arun(
            self.resolve_job,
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
            assert_safe_library_child(local_path, media_type)
            if await self._c.db.arun(self._c.db.get_active_by_local_path, str(local_path)):
                raise ValueError(f"'{row['folder_name']}' is already in active rotation or queued")

            remote_files = await self._c.rclone.list_remote_files(row["remote_path"])
            if not remote_files:
                raise ValueError(f"No media files found in remote folder '{row['remote_path']}'")

            has_remote_video = any(
                Path(str(f.get("Name", ""))).suffix.lower() in VIDEO_EXTENSIONS
                for f in remote_files
            )
            expected_total = sum(int(f.get("Size", 0) or 0) for f in remote_files)
            await self._c.db.arun(
                self.check_import_disk_space,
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
            updated = await self._c.db.arun(
                self._c.db.update_rotation,
                num_id,
                status="queued",
                size_bytes=expected_total,
                progress_text="Queued (waiting for transfer slot)...",
                progress_json=json.dumps(initial_progress),
                last_error=None,
            )
            self._c.rclone.clear_cancelled(job_key)
            self._c._spawn(
                self._c._run_import_task(
                    num_id,
                    row["remote_path"],
                    local_path,
                    expect_video=has_remote_video,
                ),
                job_key=job_key,
            )
            return {"kind": "rotation", "job_id": job_key, "item": self._c.catalog.enrich_rotation(updated or row)}

        local_path = Path(row["local_path"])
        media_type = row["media_type"]
        resolved_local = assert_safe_library_child(local_path, media_type)
        if not resolved_local.is_dir():
            raise ValueError(f"Local folder '{resolved_local}' no longer exists")
        if await self._c.db.arun(self._c.db.get_active_export_by_local_path, str(resolved_local)):
            raise ValueError(f"'{row['folder_name']}' already has a queued or active export")
        active_rot = await self._c.db.arun(self._c.db.get_active_by_local_path, str(resolved_local))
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
        updated_exp = await self._c.db.arun(
            self._c.db.update_export,
            num_id,
            status="queued",
            verified_remote=0,
            size_bytes=summary["total_bytes"],
            progress_text="Queued (waiting for transfer slot)...",
            progress_json=json.dumps(initial_progress),
            completed_at=None,
            last_error=None,
        )
        self._c.rclone.clear_cancelled(job_key)
        self._c._spawn(
            self._c.exports.run_export_task(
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
        return {"kind": "export", "job_id": job_key, "item": self._c.catalog.enrich_export(updated_exp or row)}
