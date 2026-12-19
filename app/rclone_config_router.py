from __future__ import annotations

import asyncio
import configparser
import email.parser
import email.policy
import json
import logging
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from .config import settings

logger = logging.getLogger("drivearr.rclone_config")

router = APIRouter(prefix="/api/settings/rclone-config", tags=["rclone-config"])

MAX_CONFIG_BYTES = 256 * 1024
MAX_MULTIPART_BODY_BYTES = 512 * 1024

SUPPORTED_OAUTH_PROVIDERS: dict[str, dict[str, Any]] = {
    "drive": {
        "label": "Google Drive",
        "instructions": [
            "Run the command below on a machine with a web browser and rclone installed.",
            "Sign in to your Google account and approve access when the browser opens.",
            "Copy the printed JSON token object (from { to }), then add it to a [remote] section with type = drive and token = <JSON>.",
            "Paste or upload the updated rclone.conf using Tier 1 above and click Save / Upload.",
        ],
    },
    "onedrive": {
        "label": "OneDrive",
        "instructions": [
            "Run the command below on a machine with a web browser and rclone installed.",
            "Sign in to your Microsoft account and approve access when the browser opens.",
            "Copy the printed JSON token object (from { to }), then add it to a [remote] section with type = onedrive, token = <JSON>, plus drive_id and drive_type if needed.",
            "Paste or upload the updated rclone.conf using Tier 1 above and click Save / Upload.",
        ],
    },
    "dropbox": {
        "label": "Dropbox",
        "instructions": [
            "Run the command below on a machine with a web browser and rclone installed.",
            "Sign in to your Dropbox account and approve access when the browser opens.",
            "Copy the printed JSON token object (from { to }), then add it to a [remote] section with type = dropbox and token = <JSON>.",
            "Paste or upload the updated rclone.conf using Tier 1 above and click Save / Upload.",
        ],
    },
}

_on_config_updated: Callable[[], Awaitable[None]] | None = None


def set_config_updated_callback(callback: Callable[[], Awaitable[None]] | None) -> None:
    """Register an optional async callback invoked after rclone.conf is updated."""
    global _on_config_updated
    _on_config_updated = callback


class OAuthAuthorizeRequest(BaseModel):
    provider: str


def _is_config_writable(config_path: Path) -> bool:
    if config_path.exists():
        return config_path.is_file() and os.access(config_path, os.W_OK)
    for parent in config_path.parents:
        if parent.exists():
            return parent.is_dir() and os.access(parent, os.W_OK | os.X_OK)
    return False


async def _run_rclone(*args: str, timeout: float = 15.0) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        "rclone",
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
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


async def _list_remotes_for_path(config_path: Path) -> list[str]:
    if not config_path.is_file():
        return []
    try:
        rc, stdout, _ = await _run_rclone("listremotes", "--config", str(config_path), timeout=10.0)
        if rc != 0:
            return []
        return [line.strip() for line in stdout.splitlines() if line.strip()]
    except (OSError, asyncio.TimeoutError):
        return []


def _parse_bool(value: Any, *, default: bool = True) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return default


def _parse_multipart_upload(content_type: str, body: bytes) -> tuple[bytes, bool]:
    raw_headers = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("latin-1", errors="replace")
    msg = email.parser.BytesParser(policy=email.policy.default).parsebytes(raw_headers + body)
    if not msg.is_multipart():
        raise HTTPException(status_code=400, detail="Malformed multipart/form-data payload")

    file_bytes: bytes | None = None
    backup = True
    for part in msg.iter_parts():
        disposition = part.get_content_disposition()
        if disposition != "form-data":
            continue
        field_name = part.get_param("name", header="content-disposition")
        if field_name == "file":
            payload = part.get_payload(decode=True)
            file_bytes = payload if payload is not None else b""
        elif field_name == "backup":
            raw_val = part.get_payload(decode=True)
            backup_str = raw_val.decode("utf-8", errors="replace") if raw_val is not None else ""
            backup = _parse_bool(backup_str, default=True)

    if file_bytes is None:
        raise HTTPException(status_code=400, detail="Missing 'file' field in multipart upload")
    return file_bytes, backup


async def _extract_upload_payload(request: Request) -> tuple[bytes, bool]:
    content_type = (request.headers.get("content-type") or "").strip()
    lower_ct = content_type.lower()

    if lower_ct.startswith("multipart/form-data"):
        body = await request.body()
        if len(body) > MAX_MULTIPART_BODY_BYTES:
            raise HTTPException(status_code=413, detail="Uploaded payload exceeds maximum allowed size (256 KB)")
        return _parse_multipart_upload(content_type, body)

    body = await request.body()
    if len(body) > MAX_MULTIPART_BODY_BYTES:
        raise HTTPException(status_code=413, detail="Request payload exceeds maximum allowed size (256 KB)")
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail="Expected JSON body with 'content' or multipart 'file' upload") from exc

    if not isinstance(data, dict) or not isinstance(data.get("content"), str):
        raise HTTPException(status_code=400, detail="JSON body must include a string 'content' field")

    backup = _parse_bool(data.get("backup"), default=True)
    return data["content"].encode("utf-8"), backup


def _validate_ini_content(raw_bytes: bytes) -> tuple[bytes, list[str]]:
    if len(raw_bytes) > MAX_CONFIG_BYTES:
        raise HTTPException(status_code=413, detail="rclone.conf exceeds 256 KB limit")
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Configuration content is empty")
    if b"\x00" in raw_bytes:
        raise HTTPException(status_code=400, detail="Configuration content must be valid UTF-8 text")

    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise HTTPException(status_code=400, detail="Configuration content must be valid UTF-8 text") from exc

    if text.startswith("\ufeff"):
        text = text.lstrip("\ufeff")

    if not text.strip():
        raise HTTPException(status_code=400, detail="Configuration content is empty")

    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read_string(text)
    except configparser.Error as exc:
        raise HTTPException(status_code=400, detail=f"Invalid INI configuration: {exc}") from exc

    sections = [s for s in parser.sections() if s.strip()]
    if not sections:
        raise HTTPException(status_code=400, detail="Configuration must define at least one [remote] section")

    normalized = text if text.endswith("\n") else f"{text}\n"
    normalized_bytes = normalized.encode("utf-8")
    if len(normalized_bytes) > MAX_CONFIG_BYTES:
        raise HTTPException(status_code=413, detail="rclone.conf exceeds 256 KB limit")
    return normalized_bytes, sections


async def _validate_with_rclone_cli(config_bytes: bytes) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix="drivearr-rclone-val-", suffix=".conf")
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(config_bytes)
            fh.flush()
            os.fsync(fh.fileno())
        rc, stdout, stderr = await _run_rclone("config", "file", "--config", str(tmp_path), timeout=10.0)
        if rc != 0:
            err = (stderr or stdout or f"rclone exited with status {rc}").strip()
            raise HTTPException(status_code=400, detail=f"rclone validation failed: {err}")
    except FileNotFoundError as exc:
        raise HTTPException(status_code=500, detail="rclone binary is not installed on this server") from exc
    except asyncio.TimeoutError as exc:
        raise HTTPException(status_code=504, detail="Timed out validating configuration with rclone") from exc
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


def _create_backup(target: Path) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_path = target.with_name(f"{target.name}.bak.{stamp}")
    counter = 1
    while backup_path.exists():
        backup_path = target.with_name(f"{target.name}.bak.{stamp}.{counter}")
        counter += 1

    existing = target.read_bytes()
    fd = os.open(str(backup_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(existing)
            fh.flush()
            os.fsync(fh.fileno())
    except Exception:
        try:
            backup_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    os.chmod(backup_path, 0o600)
    return backup_path


def _atomic_write_config(target: Path, config_bytes: bytes, *, backup: bool) -> str | None:
    target.parent.mkdir(parents=True, exist_ok=True)
    backup_path_str: str | None = None
    if backup and target.is_file():
        backup_path_str = str(_create_backup(target))

    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(config_bytes)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
        os.chmod(target, 0o600)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return backup_path_str


@router.get("/status")
async def get_rclone_config_status() -> dict[str, Any]:
    cfg_path = settings.rclone_config_path
    exists = cfg_path.is_file()
    writable = _is_config_writable(cfg_path)
    remotes = await _list_remotes_for_path(cfg_path) if exists else []
    return {
        "exists": exists,
        "writable": writable,
        "path": str(cfg_path),
        "remotes": remotes,
        "oauth_providers": [
            {"id": pid, "label": meta["label"]}
            for pid, meta in SUPPORTED_OAUTH_PROVIDERS.items()
        ],
    }


@router.post("/upload")
async def upload_rclone_config(request: Request) -> dict[str, Any]:
    raw_bytes, backup = await _extract_upload_payload(request)
    config_bytes, sections = _validate_ini_content(raw_bytes)
    await _validate_with_rclone_cli(config_bytes)

    cfg_path = settings.rclone_config_path
    try:
        backup_path = _atomic_write_config(cfg_path, config_bytes, backup=backup)
    except PermissionError as exc:
        raise HTTPException(status_code=500, detail=f"Permission denied writing {cfg_path}") from exc
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Failed to write {cfg_path}: {exc}") from exc

    logger.info(
        "Updated rclone.conf at %s (%d section(s), backup=%s)",
        cfg_path,
        len(sections),
        bool(backup_path),
    )

    if _on_config_updated is not None:
        await _on_config_updated()

    remotes = await _list_remotes_for_path(cfg_path)
    return {
        "ok": True,
        "path": str(cfg_path),
        "backup_path": backup_path,
        "remotes": remotes,
        "sections": sections,
    }


@router.post("/oauth/authorize-cmd")
async def get_oauth_authorize_cmd(payload: OAuthAuthorizeRequest) -> dict[str, Any]:
    provider = payload.provider.strip().lower()
    meta = SUPPORTED_OAUTH_PROVIDERS.get(provider)
    if meta is None:
        supported = ", ".join(SUPPORTED_OAUTH_PROVIDERS.keys())
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported OAuth provider '{provider}'. Supported providers: {supported}",
        )
    return {
        "provider": provider,
        "label": meta["label"],
        "command": f'rclone authorize "{provider}"',
        "instructions": meta["instructions"],
    }
