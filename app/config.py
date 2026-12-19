from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
import shutil
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .db import Database

logger = logging.getLogger("drivearr.config")

MEDIA_TYPE_MAP: dict[str, dict[str, str]] = {
    "movie": {
        "remote_subdir": "Movies",
        "local_subdir": "movies",
        "jellyfin_type": "Movie",
        "label": "Movie",
    },
    "tv": {
        "remote_subdir": "Shows",
        "local_subdir": "tv",
        "jellyfin_type": "Series",
        "label": "TV Show",
    },
}


def hash_password(password: str) -> str:
    """Hash a password using scrypt with a random 16-byte salt."""
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=16384,
        r=8,
        p=1,
        dklen=32,
    )
    return f"scrypt${salt.hex()}${digest.hex()}"


def verify_password(password: str, encoded: str) -> bool:
    """Verify a plaintext password against a stored scrypt hash."""
    if not encoded or not encoded.startswith("scrypt$"):
        return False
    parts = encoded.split("$")
    if len(parts) != 3:
        return False
    try:
        salt = bytes.fromhex(parts[1])
        expected = bytes.fromhex(parts[2])
    except ValueError:
        return False
    actual = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=16384,
        r=8,
        p=1,
        dklen=len(expected),
    )
    return hmac.compare_digest(actual, expected)


def migrate_legacy_db_if_needed(db_path: Path) -> Path | None:
    """Safely copy an existing rotator.db into drivearr.db with backup if present."""
    if db_path.exists() or db_path.name != "drivearr.db":
        return None
    legacy_db = db_path.parent / "rotator.db"
    if not legacy_db.is_file():
        return None

    db_path.parent.mkdir(parents=True, exist_ok=True)
    backup_path = db_path.parent / "rotator.db.pre-drivearr.bak"
    if not backup_path.exists():
        shutil.copy2(legacy_db, backup_path)

    tmp_dest = db_path.with_suffix(".db.migrating")
    src_conn = sqlite3.connect(str(legacy_db))
    dst_conn = sqlite3.connect(str(tmp_dest))
    try:
        with dst_conn:
            src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()
    tmp_dest.replace(db_path)
    logger.info("Migrated legacy database %s -> %s (backup saved at %s)", legacy_db, db_path, backup_path)
    return db_path


def _load_or_create_session_secret(db_path: Path) -> str:
    env_secret = os.getenv("SESSION_SECRET", "").strip()
    if env_secret:
        return env_secret

    secret_file = db_path.parent / ".session_secret"
    try:
        if secret_file.is_file():
            existing = secret_file.read_text(encoding="utf-8").strip()
            if existing:
                return existing
    except OSError:
        pass

    generated = secrets.token_hex(32)
    try:
        secret_file.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(secret_file), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(generated)
    except OSError:
        pass
    return generated


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


class Settings:
    """Container-path defaults paired with /config SQLite-persisted runtime settings."""

    def __init__(self) -> None:
        self._db: Database | None = None
        self.reload_env()

    def reload_env(self) -> None:
        self.config_dir: Path = Path(os.getenv("CONFIG_DIR", "/config"))
        self.db_path: Path = Path(os.getenv("DB_PATH", str(self.config_dir / "drivearr.db")))
        self.poster_cache_dir: Path = Path(os.getenv("POSTER_CACHE_DIR", str(self.config_dir / "posters")))
        self.rclone_config_path: Path = Path(os.getenv("RCLONE_CONFIG", str(self.config_dir / "rclone" / "rclone.conf")))
        self.local_library_root: Path = Path(os.getenv("LOCAL_LIBRARY_ROOT", "/media"))
        self.timezone: str = os.getenv("TZ", "UTC").strip() or "UTC"
        self.session_secret: str = _load_or_create_session_secret(self.db_path)

        # Environment bootstrap defaults (used unless overridden in DB settings)
        self._env_jellyfin_url: str = os.getenv("JELLYFIN_URL", "").strip().rstrip("/")
        self._env_jellyfin_public_url: str = os.getenv("JELLYFIN_PUBLIC_URL", "").strip().rstrip("/")
        self._env_jellyfin_lan_url: str = os.getenv("JELLYFIN_LAN_URL", "").strip().rstrip("/")
        self._env_jellyfin_api_key: str = os.getenv("JELLYFIN_API_KEY", "").strip()
        self._env_jellyfin_user_id: str = os.getenv("JELLYFIN_USER_ID", "").strip()
        self._env_jellyfin_library_root: str = (os.getenv("JELLYFIN_LIBRARY_ROOT", "/media").strip() or "/media").rstrip("/")
        self._env_rclone_remote: str = os.getenv("RCLONE_REMOTE", "").strip().rstrip("/")
        self._env_tmdb_api_key: str = os.getenv("TMDB_API_KEY", "").strip()
        self._env_admin_username: str = os.getenv("ADMIN_USERNAME", "admin").strip() or "admin"
        self._env_admin_password: str = os.getenv("ADMIN_PASSWORD", "").strip()
        self._env_leaving_soon_collection: str = os.getenv("LEAVING_SOON_COLLECTION", "Leaving Soon").strip() or "Leaving Soon"
        self._env_leaving_soon_days: int = _env_int("LEAVING_SOON_DAYS", 14)
        self._env_watched_auto_shorten_days: int = _env_int("WATCHED_AUTO_SHORTEN_DAYS", 0)
        self._env_min_free_disk_gib: float = _env_float("MIN_FREE_DISK_GIB", 20.0)
        self._env_auto_evict_on_low_disk: bool = os.getenv("AUTO_EVICT_ON_LOW_DISK", "false").strip().lower() == "true"
        self._env_expiry_check_interval_minutes: int = max(1, _env_int("EXPIRY_CHECK_INTERVAL_MINUTES", 60))
        self._env_max_concurrent_jobs: int = max(1, _env_int("MAX_CONCURRENT_JOBS", 2))
        self._env_rclone_bwlimit: str = os.getenv("RCLONE_BWLIMIT", "off").strip() or "off"
        self._env_webhook_url: str = os.getenv("WEBHOOK_URL", "").strip()
        self._env_telegram_bot_token: str = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        self._env_telegram_chat_id: str = os.getenv("TELEGRAM_CHAT_ID", "").strip()
        self._env_catalog_cache_ttl_seconds: int = max(10, _env_int("CATALOG_CACHE_TTL_SECONDS", 600))
        self._env_stream_token_ttl_hours: int = max(1, _env_int("STREAM_TOKEN_TTL_HOURS", 6))
        raw_cookie_secure = os.getenv("SESSION_COOKIE_SECURE", "auto").strip().lower()
        if raw_cookie_secure in {"1", "true", "yes", "on"}:
            self._env_session_cookie_secure: str = "true"
        elif raw_cookie_secure in {"0", "false", "no", "off"}:
            self._env_session_cookie_secure = "false"
        else:
            self._env_session_cookie_secure = "auto"

    def bind_db(self, db: Database | None) -> None:
        self._db = db

    def _get_str(self, key: str, fallback: str) -> str:
        if self._db is None:
            return fallback
        val = self._db.get_setting_raw(key)
        if val is None:
            return fallback
        return val

    def _get_int(self, key: str, fallback: int, *, minimum: int | None = None) -> int:
        raw = self._get_str(key, "")
        val = fallback
        if raw.strip():
            try:
                val = int(float(raw.strip()))
            except ValueError:
                val = fallback
        if minimum is not None:
            val = max(minimum, val)
        return val

    def _get_float(self, key: str, fallback: float, *, minimum: float | None = None) -> float:
        raw = self._get_str(key, "")
        val = fallback
        if raw.strip():
            try:
                val = float(raw.strip())
            except ValueError:
                val = fallback
        if minimum is not None:
            val = max(minimum, val)
        return val

    def _get_bool(self, key: str, fallback: bool) -> bool:
        raw = self._get_str(key, "")
        if not raw.strip():
            return fallback
        return raw.strip().lower() in {"1", "true", "yes", "on"}

    @property
    def jellyfin_url(self) -> str:
        return self._get_str("jellyfin_url", self._env_jellyfin_url).strip().rstrip("/")

    @property
    def jellyfin_public_url(self) -> str:
        return self._get_str("jellyfin_public_url", self._env_jellyfin_public_url).strip().rstrip("/")

    @property
    def jellyfin_lan_url(self) -> str:
        return self._get_str("jellyfin_lan_url", self._env_jellyfin_lan_url).strip().rstrip("/")

    @property
    def jellyfin_api_key(self) -> str:
        return self._get_str("jellyfin_api_key", self._env_jellyfin_api_key).strip()

    @property
    def jellyfin_user_id(self) -> str:
        return self._get_str("jellyfin_user_id", self._env_jellyfin_user_id).strip()

    @property
    def jellyfin_library_root(self) -> str:
        val = self._get_str("jellyfin_library_root", self._env_jellyfin_library_root).strip().rstrip("/")
        return val or "/media"

    @property
    def rclone_remote(self) -> str:
        return self._get_str("rclone_remote", self._env_rclone_remote).strip().rstrip("/")

    @property
    def tmdb_api_key(self) -> str:
        return self._get_str("tmdb_api_key", self._env_tmdb_api_key).strip()

    @property
    def leaving_soon_collection(self) -> str:
        return self._get_str("leaving_soon_collection", self._env_leaving_soon_collection).strip() or "Leaving Soon"

    @property
    def leaving_soon_days(self) -> int:
        return self._get_int("leaving_soon_days", self._env_leaving_soon_days, minimum=1)

    @property
    def watched_auto_shorten_days(self) -> int:
        return self._get_int("watched_auto_shorten_days", self._env_watched_auto_shorten_days, minimum=0)

    @property
    def min_free_disk_gib(self) -> float:
        return self._get_float("min_free_disk_gib", self._env_min_free_disk_gib, minimum=0.0)

    @property
    def auto_evict_on_low_disk(self) -> bool:
        return self._get_bool("auto_evict_on_low_disk", self._env_auto_evict_on_low_disk)

    @property
    def expiry_check_interval_minutes(self) -> int:
        return self._get_int("expiry_check_interval_minutes", self._env_expiry_check_interval_minutes, minimum=1)

    @property
    def max_concurrent_jobs(self) -> int:
        return self._get_int("max_concurrent_jobs", self._env_max_concurrent_jobs, minimum=1)

    @property
    def rclone_bwlimit(self) -> str:
        return self._get_str("rclone_bwlimit", self._env_rclone_bwlimit).strip() or "off"

    @property
    def webhook_url(self) -> str:
        return self._get_str("webhook_url", self._env_webhook_url).strip()

    @property
    def telegram_bot_token(self) -> str:
        return self._get_str("telegram_bot_token", self._env_telegram_bot_token).strip()

    @property
    def telegram_chat_id(self) -> str:
        return self._get_str("telegram_chat_id", self._env_telegram_chat_id).strip()

    @property
    def catalog_cache_ttl_seconds(self) -> int:
        return self._get_int("catalog_cache_ttl_seconds", self._env_catalog_cache_ttl_seconds, minimum=10)

    @property
    def stream_token_ttl_hours(self) -> int:
        return self._get_int("stream_token_ttl_hours", self._env_stream_token_ttl_hours, minimum=1)

    @property
    def session_cookie_secure(self) -> str:
        raw = self._get_str("session_cookie_secure", self._env_session_cookie_secure).strip().lower()
        if raw in {"1", "true", "yes", "on"}:
            return "true"
        if raw in {"0", "false", "no", "off"}:
            return "false"
        return "auto"

    @property
    def admin_username(self) -> str:
        return self._get_str("admin_username", self._env_admin_username).strip() or "admin"

    @property
    def auth_enabled(self) -> bool:
        if self._get_bool("auth_disabled", False):
            return False
        db_hash = self._get_str("admin_password_hash", "").strip()
        return bool(db_hash or self._env_admin_password)

    def verify_login(self, username: str, password: str) -> bool:
        if not self.auth_enabled:
            return True
        if not hmac.compare_digest(username.strip(), self.admin_username):
            return False
        db_hash = self._get_str("admin_password_hash", "").strip()
        if db_hash:
            return verify_password(password, db_hash)
        return hmac.compare_digest(password, self._env_admin_password)


settings = Settings()
