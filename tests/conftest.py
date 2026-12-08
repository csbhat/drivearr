from __future__ import annotations

import os
import tempfile
from pathlib import Path

# Ensure app.config / app.main never touch /config or /media on host during test collection.
_TMP_ROOT = Path(tempfile.mkdtemp(prefix="drivearr-pytest-"))
(_TMP_ROOT / "config" / "posters").mkdir(parents=True, exist_ok=True)
(_TMP_ROOT / "config" / "rclone").mkdir(parents=True, exist_ok=True)
(_TMP_ROOT / "media" / "movies").mkdir(parents=True, exist_ok=True)
(_TMP_ROOT / "media" / "tv").mkdir(parents=True, exist_ok=True)

os.environ.setdefault("CONFIG_DIR", str(_TMP_ROOT / "config"))
os.environ.setdefault("DB_PATH", str(_TMP_ROOT / "config" / "drivearr.db"))
os.environ.setdefault("POSTER_CACHE_DIR", str(_TMP_ROOT / "config" / "posters"))
os.environ.setdefault("RCLONE_CONFIG", str(_TMP_ROOT / "config" / "rclone" / "rclone.conf"))
os.environ.setdefault("LOCAL_LIBRARY_ROOT", str(_TMP_ROOT / "media"))
os.environ.setdefault("RCLONE_REMOTE", "")
os.environ.setdefault("ADMIN_PASSWORD", "")
