from __future__ import annotations

import asyncio
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, TypeVar

from .config import migrate_legacy_db_if_needed

_T = TypeVar("_T")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class Database:
    """Thread-safe SQLite persistence for rotations and runtime settings."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        migrate_legacy_db_if_needed(self.db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute("PRAGMA busy_timeout = 5000;")
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS rotations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    media_type TEXT NOT NULL,
                    title TEXT NOT NULL,
                    folder_name TEXT NOT NULL,
                    remote_path TEXT NOT NULL,
                    local_path TEXT NOT NULL,
                    jellyfin_path TEXT NOT NULL,
                    imported_at TEXT NOT NULL,
                    expires_at TEXT,
                    pinned INTEGER NOT NULL DEFAULT 0,
                    size_bytes INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL,
                    progress_text TEXT NOT NULL DEFAULT '',
                    progress_json TEXT,
                    jellyfin_item_id TEXT,
                    adopted INTEGER NOT NULL DEFAULT 0,
                    notified_24h INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT,
                    removed_at TEXT,
                    updated_at TEXT NOT NULL
                );
                """
            )
            cols = {r["name"] for r in cur.execute("PRAGMA table_info(rotations)").fetchall()}
            if "progress_json" not in cols:
                cur.execute("ALTER TABLE rotations ADD COLUMN progress_json TEXT;")
            if "notified_24h" not in cols:
                cur.execute("ALTER TABLE rotations ADD COLUMN notified_24h INTEGER NOT NULL DEFAULT 0;")
            rot_idx_row = cur.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = 'idx_rotations_active_local_path'"
            ).fetchone()
            if rot_idx_row and "queued" not in (rot_idx_row["sql"] or ""):
                cur.execute("DROP INDEX idx_rotations_active_local_path;")
            cur.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_rotations_active_local_path
                ON rotations(local_path)
                WHERE status IN ('queued', 'importing', 'active', 'removing');
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )
            cur.execute(
                "INSERT OR IGNORE INTO settings(key, value) VALUES ('rclone_bwlimit', 'off');"
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS exports (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    media_type TEXT NOT NULL,
                    title TEXT NOT NULL,
                    folder_name TEXT NOT NULL,
                    local_path TEXT NOT NULL,
                    remote_path TEXT NOT NULL,
                    replace_remote_folder TEXT,
                    post_action TEXT NOT NULL,
                    expires_at TEXT,
                    pinned INTEGER NOT NULL DEFAULT 0,
                    size_bytes INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL,
                    progress_text TEXT NOT NULL DEFAULT '',
                    progress_json TEXT,
                    verified_remote INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT,
                    completed_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            exp_idx_row = cur.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = 'idx_exports_active_local_path'"
            ).fetchone()
            if exp_idx_row and "queued" not in (exp_idx_row["sql"] or ""):
                cur.execute("DROP INDEX idx_exports_active_local_path;")
            cur.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_exports_active_local_path
                ON exports(local_path)
                WHERE status IN ('queued', 'exporting');
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS media_metadata (
                    cache_key TEXT PRIMARY KEY,
                    media_type TEXT NOT NULL,
                    folder_name TEXT NOT NULL,
                    local_path TEXT,
                    remote_path TEXT,
                    jellyfin_item_id TEXT,
                    title TEXT,
                    production_year INTEGER,
                    overview TEXT,
                    poster_filename TEXT,
                    poster_source TEXT NOT NULL DEFAULT 'none',
                    remote_artwork_rel TEXT,
                    updated_at TEXT NOT NULL
                );
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_media_metadata_remote
                ON media_metadata(remote_path);
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_media_metadata_local
                ON media_metadata(local_path);
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS activity_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    level TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    title TEXT NOT NULL,
                    details TEXT NOT NULL DEFAULT ''
                );
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_activity_log_created
                ON activity_log(id DESC);
                """
            )
            exp_cols = {
                row["name"] for row in cur.execute("PRAGMA table_info(exports)").fetchall()
            }
            if "replace_remote_folder" not in exp_cols:
                cur.execute("ALTER TABLE exports ADD COLUMN replace_remote_folder TEXT;")
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    async def arun(self, fn: Callable[..., _T], *args: Any, **kwargs: Any) -> _T:
        """Execute a synchronous database call off the asyncio event loop."""
        return await asyncio.to_thread(fn, *args, **kwargs)

    def get_setting_raw(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else None

    def get_setting(self, key: str, default: str = "") -> str:
        val = self.get_setting_raw(key)
        return val if val is not None else default

    def set_setting(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO settings(key, value) VALUES(?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, value),
            )
            self._conn.commit()

    def set_settings(self, values: dict[str, str]) -> None:
        if not values:
            return
        with self._lock:
            self._conn.executemany(
                """
                INSERT INTO settings(key, value) VALUES(?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                list(values.items()),
            )
            self._conn.commit()

    def delete_setting(self, key: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM settings WHERE key = ?", (key,))
            self._conn.commit()

    def migrate_library_paths_if_needed(self, target_root: Path) -> int:
        """Remap legacy local_path prefixes (e.g. /old/library/movies/X) to target_root safely."""
        clean_root = str(target_root).rstrip("/")
        if not clean_root:
            return 0

        def _remap(path_val: str | None) -> str | None:
            if not path_val:
                return None
            norm = path_val.replace("\\", "/")
            if norm.startswith(f"{clean_root}/movies/") or norm.startswith(f"{clean_root}/tv/"):
                return None
            for sub in ("/movies/", "/tv/"):
                idx = norm.rfind(sub)
                if idx != -1:
                    return f"{clean_root}{norm[idx:]}"
            return None

        with self._lock:
            candidates: list[tuple[str, str, int | str, str]] = []
            for table, pk_col in (("rotations", "id"), ("exports", "id"), ("media_metadata", "cache_key")):
                rows = self._conn.execute(f"SELECT {pk_col}, local_path FROM {table} WHERE local_path IS NOT NULL").fetchall()
                for row in rows:
                    new_path = _remap(row["local_path"])
                    if new_path and new_path != row["local_path"]:
                        candidates.append((table, pk_col, row[pk_col], new_path))

            if not candidates:
                return 0

            # Safe SQLite backup before mutating existing paths
            backup_path = self.db_path.with_name(f"{self.db_path.name}.pre-path-migration.bak")
            if not backup_path.exists():
                bak_conn = sqlite3.connect(str(backup_path))
                try:
                    with bak_conn:
                        self._conn.backup(bak_conn)
                finally:
                    bak_conn.close()

            updated = 0
            for table, pk_col, pk_val, new_path in candidates:
                if table == "rotations":
                    try:
                        self._conn.execute(
                            f"UPDATE {table} SET local_path = ? WHERE {pk_col} = ?",
                            (new_path, pk_val),
                        )
                        updated += 1
                    except sqlite3.IntegrityError:
                        # Unique index on active local_path if duplicate exists; skip safely
                        continue
                elif table == "exports":
                    try:
                        self._conn.execute(
                            f"UPDATE {table} SET local_path = ? WHERE {pk_col} = ?",
                            (new_path, pk_val),
                        )
                        updated += 1
                    except sqlite3.IntegrityError:
                        continue
                else:
                    self._conn.execute(
                        f"UPDATE {table} SET local_path = ? WHERE {pk_col} = ?",
                        (new_path, pk_val),
                    )
                    updated += 1
            self._conn.commit()
            return updated

    def get_bwlimit(self, default: str = "off") -> str:
        val = self.get_setting("rclone_bwlimit", "").strip()
        return val or default

    def set_bwlimit(self, value: str) -> str:
        cleaned = (value or "").strip() or "off"
        self.set_setting("rclone_bwlimit", cleaned)
        return cleaned

    def create_rotation(
        self,
        *,
        media_type: str,
        title: str,
        folder_name: str,
        remote_path: str,
        local_path: str,
        jellyfin_path: str,
        expires_at: str | None,
        pinned: bool,
        status: str,
        size_bytes: int = 0,
        adopted: bool = False,
        progress_text: str = "",
        progress_json: str | None = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO rotations (
                    media_type, title, folder_name, remote_path, local_path,
                    jellyfin_path, imported_at, expires_at, pinned, size_bytes,
                    status, progress_text, progress_json, adopted, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    media_type,
                    title,
                    folder_name,
                    remote_path,
                    local_path,
                    jellyfin_path,
                    now,
                    expires_at,
                    1 if pinned else 0,
                    size_bytes,
                    status,
                    progress_text,
                    progress_json,
                    1 if adopted else 0,
                    now,
                ),
            )
            self._conn.commit()
            return self.get_rotation(cur.lastrowid)  # type: ignore[return-value]

    def get_rotation(self, rotation_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM rotations WHERE id = ?", (rotation_id,)).fetchone()
            return dict(row) if row else None

    def get_active_by_local_path(self, local_path: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM rotations
                WHERE local_path = ? AND status IN ('queued', 'importing', 'active', 'removing')
                """,
                (local_path,),
            ).fetchone()
            return dict(row) if row else None

    def list_rotations(self, statuses: tuple[str, ...] | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if statuses:
                placeholders = ",".join("?" for _ in statuses)
                rows = self._conn.execute(
                    f"SELECT * FROM rotations WHERE status IN ({placeholders}) ORDER BY id DESC",
                    statuses,
                ).fetchall()
            else:
                rows = self._conn.execute("SELECT * FROM rotations ORDER BY id DESC").fetchall()
            return [dict(r) for r in rows]

    def list_jobs(self, tracked_ids: list[int] | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if tracked_ids:
                placeholders = ",".join("?" for _ in tracked_ids)
                rows = self._conn.execute(
                    f"""
                    SELECT id, remote_path, status, size_bytes, progress_text, progress_json, last_error
                    FROM rotations
                    WHERE status IN ('queued', 'importing', 'removing')
                       OR id IN ({placeholders})
                    ORDER BY id DESC
                    """,
                    tracked_ids,
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT id, remote_path, status, size_bytes, progress_text, progress_json, last_error
                    FROM rotations
                    WHERE status IN ('queued', 'importing', 'removing')
                    ORDER BY id DESC
                    """
                ).fetchall()
            return [dict(r) for r in rows]

    def update_rotation(self, rotation_id: int, **fields: Any) -> dict[str, Any] | None:
        if not fields:
            return self.get_rotation(rotation_id)
        fields["updated_at"] = utc_now_iso()
        assignments = ", ".join(f"{k} = ?" for k in fields)
        values = list(fields.values()) + [rotation_id]
        with self._lock:
            self._conn.execute(f"UPDATE rotations SET {assignments} WHERE id = ?", values)
            self._conn.commit()
            return self.get_rotation(rotation_id)

    def mark_interrupted_jobs(self) -> None:
        """Recover rows stuck in 'queued', 'importing', 'removing', or 'exporting' if container restarted mid-operation."""
        now = utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                UPDATE rotations
                SET status = 'failed',
                    last_error = 'Interrupted by container restart',
                    updated_at = ?
                WHERE status IN ('queued', 'importing')
                """,
                (now,),
            )
            self._conn.execute(
                """
                UPDATE rotations
                SET status = 'active',
                    last_error = 'Removal interrupted by container restart',
                    updated_at = ?
                WHERE status = 'removing'
                """,
                (now,),
            )
            self._conn.execute(
                """
                UPDATE exports
                SET status = 'failed',
                    last_error = 'Export interrupted by container restart',
                    updated_at = ?
                WHERE status IN ('queued', 'exporting')
                """,
                (now,),
            )
            self._conn.commit()

    def create_export(
        self,
        *,
        media_type: str,
        title: str,
        folder_name: str,
        local_path: str,
        remote_path: str,
        replace_remote_folder: str | None = None,
        post_action: str,
        expires_at: str | None,
        pinned: bool,
        size_bytes: int,
        status: str = "queued",
        progress_text: str = "",
        progress_json: str | None = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO exports (
                    media_type, title, folder_name, local_path, remote_path,
                    replace_remote_folder, post_action, expires_at, pinned, size_bytes, status,
                    progress_text, progress_json, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    media_type,
                    title,
                    folder_name,
                    local_path,
                    remote_path,
                    replace_remote_folder,
                    post_action,
                    expires_at,
                    1 if pinned else 0,
                    size_bytes,
                    status,
                    progress_text,
                    progress_json,
                    now,
                    now,
                ),
            )
            self._conn.commit()
            return self.get_export(cur.lastrowid)  # type: ignore[return-value]

    def get_export(self, export_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM exports WHERE id = ?", (export_id,)).fetchone()
            return dict(row) if row else None

    def get_active_export_by_local_path(self, local_path: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM exports WHERE local_path = ? AND status IN ('queued', 'exporting')",
                (local_path,),
            ).fetchone()
            return dict(row) if row else None

    def list_exports(self, statuses: tuple[str, ...] | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if statuses:
                placeholders = ",".join("?" for _ in statuses)
                rows = self._conn.execute(
                    f"SELECT * FROM exports WHERE status IN ({placeholders}) ORDER BY id DESC",
                    statuses,
                ).fetchall()
            else:
                rows = self._conn.execute("SELECT * FROM exports ORDER BY id DESC").fetchall()
            return [dict(r) for r in rows]

    def list_export_jobs(self, tracked_ids: list[int] | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if tracked_ids:
                placeholders = ",".join("?" for _ in tracked_ids)
                rows = self._conn.execute(
                    f"""
                    SELECT id, local_path, remote_path, post_action, status, size_bytes,
                           progress_text, progress_json, verified_remote, last_error
                    FROM exports
                    WHERE status IN ('queued', 'exporting')
                       OR id IN ({placeholders})
                    ORDER BY id DESC
                    """,
                    tracked_ids,
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT id, local_path, remote_path, post_action, status, size_bytes,
                           progress_text, progress_json, verified_remote, last_error
                    FROM exports
                    WHERE status IN ('queued', 'exporting')
                    ORDER BY id DESC
                    """
                ).fetchall()
            return [dict(r) for r in rows]

    def update_export(self, export_id: int, **fields: Any) -> dict[str, Any] | None:
        if not fields:
            return self.get_export(export_id)
        fields["updated_at"] = utc_now_iso()
        assignments = ", ".join(f"{k} = ?" for k in fields)
        values = list(fields.values()) + [export_id]
        with self._lock:
            self._conn.execute(f"UPDATE exports SET {assignments} WHERE id = ?", values)
            self._conn.commit()
            return self.get_export(export_id)

    def delete_rotation(self, rotation_id: int) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM rotations WHERE id = ?", (rotation_id,))
            self._conn.commit()

    def delete_history_row(self, rotation_id: int) -> None:
        self.delete_rotation(rotation_id)

    def get_media_metadata(self, cache_key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM media_metadata WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
            return dict(row) if row else None

    def list_all_media_metadata(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM media_metadata").fetchall()
            return [dict(r) for r in rows]

    def rename_remote_references(
        self,
        *,
        old_remote_path: str,
        new_remote_path: str,
        new_folder_name: str,
        old_cache_key: str,
        new_cache_key: str,
    ) -> dict[str, int]:
        now = utc_now_iso()
        with self._lock:
            cur_rot = self._conn.execute(
                """
                UPDATE rotations
                SET remote_path = ?, folder_name = ?, updated_at = ?
                WHERE remote_path = ?
                """,
                (new_remote_path, new_folder_name, now, old_remote_path),
            )
            cur_exp = self._conn.execute(
                """
                UPDATE exports
                SET remote_path = ?, updated_at = ?
                WHERE remote_path = ?
                """,
                (new_remote_path, now, old_remote_path),
            )
            if old_cache_key != new_cache_key:
                # Remove any stale placeholder at new_cache_key if old_cache_key has metadata being moved.
                has_old_key = self._conn.execute(
                    "SELECT 1 FROM media_metadata WHERE cache_key = ?",
                    (old_cache_key,),
                ).fetchone()
                if has_old_key:
                    self._conn.execute(
                        "DELETE FROM media_metadata WHERE cache_key = ?",
                        (new_cache_key,),
                    )
                    cur_meta = self._conn.execute(
                        """
                        UPDATE media_metadata
                        SET cache_key = ?, folder_name = ?, remote_path = ?, updated_at = ?
                        WHERE cache_key = ?
                        """,
                        (new_cache_key, new_folder_name, new_remote_path, now, old_cache_key),
                    )
                else:
                    cur_meta = self._conn.execute(
                        """
                        UPDATE media_metadata
                        SET folder_name = ?, remote_path = ?, updated_at = ?
                        WHERE remote_path = ?
                        """,
                        (new_folder_name, new_remote_path, now, old_remote_path),
                    )
            else:
                cur_meta = self._conn.execute(
                    """
                    UPDATE media_metadata
                    SET folder_name = ?, remote_path = ?, updated_at = ?
                    WHERE remote_path = ? OR cache_key = ?
                    """,
                    (new_folder_name, new_remote_path, now, old_remote_path, old_cache_key),
                )
            self._conn.commit()
            return {
                "rotations": cur_rot.rowcount,
                "exports": cur_exp.rowcount,
                "media_metadata": cur_meta.rowcount,
            }

    def upsert_media_metadata(
        self,
        *,
        cache_key: str,
        media_type: str,
        folder_name: str,
        local_path: str | None = None,
        remote_path: str | None = None,
        jellyfin_item_id: str | None = None,
        title: str | None = None,
        production_year: int | None = None,
        overview: str | None = None,
        poster_filename: str | None = None,
        poster_source: str = "none",
        remote_artwork_rel: str | None = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO media_metadata (
                    cache_key, media_type, folder_name, local_path, remote_path,
                    jellyfin_item_id, title, production_year, overview,
                    poster_filename, poster_source, remote_artwork_rel, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    local_path = COALESCE(excluded.local_path, media_metadata.local_path),
                    remote_path = COALESCE(excluded.remote_path, media_metadata.remote_path),
                    jellyfin_item_id = COALESCE(excluded.jellyfin_item_id, media_metadata.jellyfin_item_id),
                    title = COALESCE(excluded.title, media_metadata.title),
                    production_year = COALESCE(excluded.production_year, media_metadata.production_year),
                    overview = COALESCE(excluded.overview, media_metadata.overview),
                    poster_filename = COALESCE(excluded.poster_filename, media_metadata.poster_filename),
                    poster_source = CASE
                        WHEN excluded.poster_filename IS NOT NULL THEN excluded.poster_source
                        WHEN media_metadata.poster_filename IS NOT NULL THEN media_metadata.poster_source
                        ELSE excluded.poster_source
                    END,
                    remote_artwork_rel = COALESCE(excluded.remote_artwork_rel, media_metadata.remote_artwork_rel),
                    updated_at = excluded.updated_at
                """,
                (
                    cache_key,
                    media_type,
                    folder_name,
                    local_path,
                    remote_path,
                    jellyfin_item_id,
                    title,
                    production_year,
                    overview,
                    poster_filename,
                    poster_source,
                    remote_artwork_rel,
                    now,
                ),
            )
            self._conn.commit()
            return self.get_media_metadata(cache_key)  # type: ignore[return-value]

    def delete_media_metadata(self, cache_key: str) -> dict[str, Any] | None:
        """Delete a single media_metadata row by cache_key and return the removed row."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM media_metadata WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
            if not row:
                return None
            self._conn.execute("DELETE FROM media_metadata WHERE cache_key = ?", (cache_key,))
            self._conn.commit()
            return dict(row)

    def delete_media_metadata_keys(self, cache_keys: list[str]) -> list[dict[str, Any]]:
        """Delete multiple media_metadata rows by cache_key and return removed rows."""
        clean_keys = [k for k in dict.fromkeys(cache_keys) if k]
        if not clean_keys:
            return []
        placeholders = ",".join("?" for _ in clean_keys)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM media_metadata WHERE cache_key IN ({placeholders})",
                tuple(clean_keys),
            ).fetchall()
            if not rows:
                return []
            self._conn.execute(
                f"DELETE FROM media_metadata WHERE cache_key IN ({placeholders})",
                tuple(clean_keys),
            )
            self._conn.commit()
            return [dict(r) for r in rows]

    def cleanup_purged_remote(
        self,
        *,
        remote_path: str,
        cache_key: str | None = None,
        delete_inactive_rotations: bool = False,
    ) -> dict[str, int]:
        """Remove stale metadata (and optionally inactive rotation rows) for a purged remote folder."""
        with self._lock:
            if cache_key:
                cur_meta = self._conn.execute(
                    "DELETE FROM media_metadata WHERE remote_path = ? OR cache_key = ?",
                    (remote_path, cache_key),
                )
            else:
                cur_meta = self._conn.execute(
                    "DELETE FROM media_metadata WHERE remote_path = ?",
                    (remote_path,),
                )
            rot_deleted = 0
            if delete_inactive_rotations:
                cur_rot = self._conn.execute(
                    """
                    DELETE FROM rotations
                    WHERE remote_path = ?
                      AND status NOT IN ('queued', 'importing', 'active', 'removing')
                    """,
                    (remote_path,),
                )
                rot_deleted = cur_rot.rowcount
            self._conn.commit()
            return {"media_metadata": cur_meta.rowcount, "rotations": rot_deleted}

    def check_ok(self) -> bool:
        """Verify local SQLite database connectivity."""
        with self._lock:
            row = self._conn.execute("SELECT 1").fetchone()
            return bool(row and row[0] == 1)

    def log_activity(
        self,
        *,
        level: str,
        event_type: str,
        title: str,
        details: str = "",
    ) -> dict[str, Any]:
        clean_level = level if level in {"info", "success", "warning", "error"} else "info"
        now = utc_now_iso()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO activity_log (created_at, level, event_type, title, details)
                VALUES (?, ?, ?, ?, ?)
                """,
                (now, clean_level, event_type.strip(), title.strip(), details.strip()),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM activity_log WHERE id = ?",
                (cur.lastrowid,),
            ).fetchone()
            return dict(row)  # type: ignore[arg-type]

    def prune_activity_log(self, max_rows: int = 500) -> int:
        """Trim older activity_log rows beyond max_rows outside the insert hot path."""
        keep = max(1, int(max_rows))
        with self._lock:
            cur = self._conn.execute(
                """
                DELETE FROM activity_log
                WHERE id NOT IN (SELECT id FROM activity_log ORDER BY id DESC LIMIT ?)
                """,
                (keep,),
            )
            self._conn.commit()
            return int(cur.rowcount or 0)

    def list_activity(self, limit: int = 100, event_type: str | None = None) -> list[dict[str, Any]]:
        clamped = max(1, min(int(limit), 500))
        cleaned_type = (event_type or "").strip()
        with self._lock:
            if cleaned_type and cleaned_type.lower() != "all":
                rows = self._conn.execute(
                    "SELECT * FROM activity_log WHERE event_type = ? ORDER BY id DESC LIMIT ?",
                    (cleaned_type, clamped),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM activity_log ORDER BY id DESC LIMIT ?",
                    (clamped,),
                ).fetchall()
            return [dict(r) for r in rows]
