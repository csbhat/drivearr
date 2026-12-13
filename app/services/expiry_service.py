from __future__ import annotations

import asyncio
import logging
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from ..config import settings
from .common import assert_safe_library_child, compute_expires_at, parse_iso

if TYPE_CHECKING:
    from ..rotator_service import RotatorService

logger = logging.getLogger("drivearr.service")


class ExpiryService:
    """Rotation expiry policies, low-disk eviction, removal verification, and Jellyfin Leaving Soon sync."""

    def __init__(self, coordinator: RotatorService) -> None:
        self._c = coordinator

    async def extend_rotation(
        self,
        rotation_id: int,
        *,
        days: int | None = None,
        expires_at: str | None = None,
    ) -> dict[str, Any]:
        row = await self._c.db.arun(self._c.db.get_rotation, rotation_id)
        if not row or row["status"] != "active":
            raise ValueError("Active rotation item not found")

        if expires_at:
            new_expires = compute_expires_at(expires_at=expires_at)
        elif days is not None:
            if days < 1 or days > 3650:
                raise ValueError("days must be between 1 and 3650")
            now = datetime.now(timezone.utc)
            current_exp = parse_iso(row.get("expires_at"))
            base = current_exp if (current_exp and current_exp > now) else now
            new_expires = (base + timedelta(days=days)).isoformat()
        else:
            raise ValueError("Provide either days or expires_at")

        new_exp_dt = parse_iso(new_expires)
        reset_24h = (
            0
            if (new_exp_dt and (new_exp_dt - datetime.now(timezone.utc)).total_seconds() > 86400)
            else int(row.get("notified_24h") or 0)
        )
        updated = await self._c.db.arun(
            self._c.db.update_rotation,
            rotation_id,
            expires_at=new_expires,
            notified_24h=reset_24h,
            last_error=None,
        )
        await self._c.sync_leaving_soon()
        self._c._log("info", "expiry", f"Extended expiry: {row['title']}", new_expires)
        jf_items = await self._c.jellyfin.get_library_index()
        meta_maps = await self._c.db.arun(self._c.catalog.metadata_lookup_maps)
        latest = await self._c.db.arun(self._c.db.get_rotation, rotation_id) or updated or row
        return await asyncio.to_thread(
            self._c.catalog.enrich_rotation,
            latest,
            jf_items=jf_items,
            meta_maps=meta_maps,
        )

    async def set_expiry(
        self,
        rotation_id: int,
        *,
        days_left: float | None = None,
        expires_at: str | None = None,
    ) -> dict[str, Any]:
        row = await self._c.db.arun(self._c.db.get_rotation, rotation_id)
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
        updated = await self._c.db.arun(
            self._c.db.update_rotation,
            rotation_id,
            expires_at=target_dt.isoformat(),
            pinned=0,
            notified_24h=reset_24h,
            last_error=None,
        )
        await self._c.sync_leaving_soon()
        self._c._log("info", "expiry", f"Updated expiry: {row['title']}", target_dt.isoformat())
        jf_items = await self._c.jellyfin.get_library_index()
        meta_maps = await self._c.db.arun(self._c.catalog.metadata_lookup_maps)
        latest = await self._c.db.arun(self._c.db.get_rotation, rotation_id) or updated or row
        return await asyncio.to_thread(
            self._c.catalog.enrich_rotation,
            latest,
            jf_items=jf_items,
            meta_maps=meta_maps,
        )

    async def set_pinned(self, rotation_id: int, pinned: bool) -> dict[str, Any]:
        row = await self._c.db.arun(self._c.db.get_rotation, rotation_id)
        if not row or row["status"] != "active":
            raise ValueError("Active rotation item not found")

        updates: dict[str, Any] = {"pinned": 1 if pinned else 0, "last_error": None}
        if not pinned and not row.get("expires_at"):
            updates["expires_at"] = compute_expires_at(ttl_days=30)

        updated = await self._c.db.arun(self._c.db.update_rotation, rotation_id, **updates)
        await self._c.sync_leaving_soon()
        self._c._log("info", "expiry", f"{'Pinned' if pinned else 'Unpinned'}: {row['title']}", row["local_path"])
        latest = await self._c.db.arun(self._c.db.get_rotation, rotation_id) or updated or row
        return await asyncio.to_thread(self._c.catalog.enrich_rotation, latest)

    async def remove_rotation(self, rotation_id: int, *, is_auto: bool = False) -> dict[str, Any]:
        row = await self._c.db.arun(self._c.db.get_rotation, rotation_id)
        if not row:
            raise ValueError("Rotation item not found")
        if row["status"] != "active":
            raise ValueError(f"Item is currently '{row['status']}' and cannot be removed")
        if is_auto and row["pinned"]:
            raise ValueError("Refusing auto-removal of pinned item")

        local_path = Path(row["local_path"])
        resolved = assert_safe_library_child(local_path, row["media_type"])
        await self._c.db.arun(
            self._c.db.update_rotation,
            rotation_id,
            status="removing",
            progress_text="Verifying remote files...",
        )

        try:
            if resolved.exists():
                ok, verify_msg = await self._c.rclone.verify_local_backed_up_on_remote(resolved, row["remote_path"])
                if not ok:
                    await self._c.db.arun(
                        self._c.db.update_rotation,
                        rotation_id,
                        status="active",
                        progress_text="",
                        last_error=f"Safety check blocked deletion: {verify_msg}",
                    )
                    raise RuntimeError(f"Safety check blocked deletion: {verify_msg}")

                await self._c.posters.snapshot_before_delete(
                    media_type=row["media_type"],
                    folder_name=row["folder_name"],
                    local_path=resolved,
                    remote_path=row["remote_path"],
                    jellyfin_path=row["jellyfin_path"],
                )
                await self._c.db.arun(
                    self._c.db.update_rotation, rotation_id, progress_text="Deleting local folder..."
                )
                await asyncio.to_thread(self._c._rmtree, resolved)
            else:
                remote_files = await self._c.rclone.list_remote_files(row["remote_path"])
                if not remote_files:
                    raise RuntimeError(f"No remote files found at {row['remote_path']}")

            now_iso = datetime.now(timezone.utc).isoformat()
            updated = await self._c.db.arun(
                self._c.db.update_rotation,
                rotation_id,
                status="removed",
                removed_at=now_iso,
                progress_text="Removed",
                last_error=None,
            )
            await self._c.sync_leaving_soon()
            await self._c.jellyfin.refresh_library()
            freed_gib = (row.get("size_bytes") or 0) / (1024 ** 3)
            self._c._log(
                "success",
                "removal",
                f"{'Auto-removed' if is_auto else 'Removed'} local copy: {row['title']}",
                f"Freed {freed_gib:.2f} GiB · {row['local_path']}",
            )
            return self._c.catalog.enrich_rotation(updated or row)
        except Exception as exc:
            self._c._log("error", "removal", f"Removal failed: {row['title']}", str(exc))
            current = await self._c.db.arun(self._c.db.get_rotation, rotation_id)
            if current and current["status"] == "removing":
                await self._c.db.arun(
                    self._c.db.update_rotation,
                    rotation_id,
                    status="active",
                    progress_text="",
                    last_error=str(exc),
                )
            raise

    async def unmanage_rotation(self, rotation_id: int) -> dict[str, Any]:
        """Stop rotating an active item while keeping local and remote files untouched."""
        row = await self._c.db.arun(self._c.db.get_rotation, rotation_id)
        if not row:
            raise ValueError("Rotation item not found")
        if row["status"] != "active":
            raise ValueError(f"Item is currently '{row['status']}' and cannot be unmanaged")

        await self._c.db.arun(self._c.db.delete_rotation, rotation_id)
        await self._c.sync_leaving_soon()
        self._c._log("info", "unmanage", f"Unmanaged (kept local): {row['title']}", row["local_path"])
        return {
            "id": rotation_id,
            "unmanaged": True,
            "folder_name": row["folder_name"],
            "local_path": row["local_path"],
        }

    async def sync_leaving_soon(self) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        cutoff = now + timedelta(days=settings.leaving_soon_days)
        active_rows = await self._c.db.arun(self._c.db.list_rotations, ("active",))

        desired_paths: list[str] = []
        path_to_row_id: dict[str, int] = {}
        for row in active_rows:
            if row["pinned"]:
                continue
            exp = parse_iso(row.get("expires_at"))
            if exp is None:
                continue
            if exp <= cutoff:
                desired_paths.append(row["jellyfin_path"])
                path_to_row_id[row["jellyfin_path"]] = row["id"]

        result = await self._c.jellyfin.sync_leaving_soon(settings.leaving_soon_collection, desired_paths)
        if result.get("synced"):
            for jf_path, item_id in result.get("matched_paths", {}).items():
                rid = path_to_row_id.get(jf_path)
                if rid:
                    await self._c.db.arun(self._c.db.update_rotation, rid, jellyfin_item_id=item_id)
        self._c._last_sync_result = result
        if result.get("synced") and (result.get("added") or result.get("removed")):
            self._c._log(
                "info",
                "jellyfin",
                "Updated Leaving Soon collection",
                f"+{result.get('added', 0)} / -{result.get('removed', 0)} ({result.get('members', 0)} total)",
            )
        elif not result.get("synced") and result.get("reason") != "JELLYFIN_API_KEY not configured":
            self._c._log(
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

        items = jf_items if jf_items is not None else await self._c.jellyfin.get_library_index(force_refresh=True)
        if not items:
            return []

        target_dt = datetime.now(timezone.utc) + timedelta(days=shorten_days)
        shortened_ids: list[int] = []
        active_rows = await self._c.db.arun(self._c.db.list_rotations, ("active",))
        for row in active_rows:
            if row["pinned"]:
                continue
            jf_item = self._c.jellyfin.match_library_item(
                items,
                jellyfin_paths=[row["jellyfin_path"]] if row.get("jellyfin_path") else [],
                media_type=row["media_type"],
                title_hint=row["title"],
                folder_name=row["folder_name"],
            )
            if not jf_item or not (jf_item.get("UserData") or {}).get("Played"):
                continue
            cur_exp = parse_iso(row.get("expires_at"))
            if cur_exp is None or cur_exp > target_dt:
                await self._c.db.arun(self._c.db.update_rotation, row["id"], expires_at=target_dt.isoformat())
                shortened_ids.append(row["id"])
                logger.info(
                    "Auto-shortened watched item %s (%s) to %dd remaining",
                    row["id"],
                    row["title"],
                    shorten_days,
                )
        return shortened_ids

    async def evict_for_low_disk(self) -> tuple[list[int], list[dict[str, Any]]]:
        """Evict oldest unpinned, Drive-verified rotations while free space is below min_free_disk_gib."""
        if not settings.auto_evict_on_low_disk or settings.min_free_disk_gib <= 0:
            return [], []

        min_free_bytes = int(settings.min_free_disk_gib * (1024 ** 3))
        if self._c._get_free_disk_bytes() >= min_free_bytes:
            return [], []

        active_rows = await self._c.db.arun(self._c.db.list_rotations, ("active",))
        candidates = sorted(
            active_rows,
            key=lambda r: (r.get("imported_at") or "", r["id"]),
        )
        evicted: list[int] = []
        errors: list[dict[str, Any]] = []
        for row in candidates:
            if self._c._get_free_disk_bytes() >= min_free_bytes:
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

    async def run_expiry_cycle(self) -> dict[str, Any]:
        async with self._c._expiry_lock:
            watched_shortened = await self.shorten_watched_rotations()
            now = datetime.now(timezone.utc)
            active_rows = await self._c.db.arun(self._c.db.list_rotations, ("active",))
            expired_ids: list[int] = []
            removed: list[int] = []
            errors: list[dict[str, Any]] = []
            warned_24h: list[int] = []

            for row in active_rows:
                if row["pinned"]:
                    continue
                exp = parse_iso(row.get("expires_at"))
                if exp is None:
                    continue
                remaining_sec = (exp - now).total_seconds()
                if remaining_sec <= 0:
                    expired_ids.append(row["id"])
                elif remaining_sec <= 86400 and not row.get("notified_24h"):
                    await self._c.db.arun(self._c.db.update_rotation, row["id"], notified_24h=1)
                    warned_24h.append(row["id"])
                    hours_left = max(1, round(remaining_sec / 3600))
                    local_exp = exp.astimezone(ZoneInfo(settings.timezone)).strftime("%Y-%m-%d %H:%M %Z")
                    self._c._notify(
                        f"Expiring Soon (<24h): {row['title']}",
                        f"'{row['title']}' expires in ~{hours_left}h ({local_exp}).",
                    )

            for rid in expired_ids:
                row_before = await self._c.db.arun(self._c.db.get_rotation, rid)
                try:
                    removed_item = await self.remove_rotation(rid, is_auto=True)
                    removed.append(rid)
                    freed_gib = (removed_item.get("size_bytes") or (row_before or {}).get("size_bytes") or 0) / (1024 ** 3)
                    title = removed_item.get("title") or (row_before or {}).get("title") or f"Rotation #{rid}"
                    self._c._notify(
                        f"Auto-Deleted: {title}",
                        f"Removed expired '{title}' from local library (remote verified on Drive). Freed {freed_gib:.2f} GiB.",
                    )
                except Exception as exc:
                    logger.error("Auto-expiry skipped/failed for rotation %s: %s", rid, exc)
                    errors.append({"id": rid, "error": str(exc)})

            low_disk_evicted, evict_errors = await self.evict_for_low_disk()
            for ev_id in low_disk_evicted:
                ev_row = await self._c.db.arun(self._c.db.get_rotation, ev_id)
                if ev_row:
                    freed_gib = (ev_row.get("size_bytes") or 0) / (1024 ** 3)
                    self._c._notify(
                        f"Low-Disk Auto-Evicted: {ev_row['title']}",
                        f"Evicted '{ev_row['title']}' to maintain free disk reserve. Freed {freed_gib:.2f} GiB.",
                        priority="high",
                    )
            errors.extend(evict_errors)
            sync_res = await self._c.sync_leaving_soon()
            await self._c.db.arun(self._c.db.prune_activity_log)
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
