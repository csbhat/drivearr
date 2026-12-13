from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import mimetypes
import re
import socket
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlencode

import httpx

from ..config import settings
from ..rclone_client import VIDEO_EXTENSIONS, clean_display_title

if TYPE_CHECKING:
    from ..rotator_service import RotatorService

logger = logging.getLogger("drivearr.stream")

_NAT_SPLIT_RE = re.compile(r"(\d+)")
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._ -]+")


class StreamTokenInvalidError(PermissionError):
    """Raised when a stream token is malformed, tampered, or revoked."""


class StreamTokenExpiredError(PermissionError):
    """Raised when a stream token has passed its expiration timestamp."""


def natural_sort_key(text: str) -> list[tuple[int, int | str]]:
    """Sort key splitting digit runs so Episode 2 precedes Episode 10."""
    parts: list[tuple[int, int | str]] = []
    for chunk in _NAT_SPLIT_RE.split(text.lower()):
        if not chunk:
            continue
        if chunk.isdigit():
            parts.append((0, int(chunk)))
        else:
            parts.append((1, chunk))
    return parts


def sanitize_playlist_filename(title: str) -> str:
    cleaned = _SAFE_FILENAME_RE.sub("", title or "").strip(" ._-")
    return cleaned[:100] or "playlist"


def validate_stream_rel_path(remote_rel_path: str) -> str:
    """Validate a path relative to settings.rclone_remote under Movies/ or Shows/."""
    if not settings.rclone_remote:
        raise ValueError("rclone remote is not configured")
    cleaned = (remote_rel_path or "").strip()
    if not cleaned or cleaned.startswith("/") or "\\" in cleaned or "\x00" in cleaned:
        raise ValueError("Invalid stream relative path")
    parts = cleaned.split("/")
    if len(parts) < 3 or any(p in {"", ".", ".."} for p in parts):
        raise ValueError("Stream path must target a file inside a Movies/ or Shows/ title folder")
    parent_remote = f"{settings.rclone_remote}/{parts[0]}/{parts[1]}"
    from ..rclone_client import RcloneClient

    RcloneClient.validate_remote_child_path(parent_remote)
    return cleaned


def _pick_free_localhost_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _sign_stream_payload(payload_b64: str) -> str:
    digest = hmac.new(
        settings.session_secret.encode("utf-8"),
        f"stream:{payload_b64}".encode("ascii"),
        hashlib.sha256,
    ).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


class StreamService:
    """Internal rclone HTTP server manager, HMAC token signer, and HTTP Range stream proxy."""

    def __init__(self, coordinator: RotatorService) -> None:
        self._c = coordinator
        self._lock = asyncio.Lock()
        self._proc: asyncio.subprocess.Process | None = None
        self._port: int | None = None
        self._remote_root: str | None = None
        self._http_client: httpx.AsyncClient | None = None

    def _get_http_client(self) -> httpx.AsyncClient:
        if self._http_client is None or self._http_client.is_closed:
            self._http_client = httpx.AsyncClient(
                timeout=httpx.Timeout(connect=10.0, read=None, write=10.0, pool=10.0),
                follow_redirects=False,
            )
        return self._http_client

    async def _stop_proc_unlocked(self) -> None:
        proc = self._proc
        self._proc = None
        self._port = None
        self._remote_root = None
        if proc is not None and proc.returncode is None:
            try:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), timeout=3.0)
            except (ProcessLookupError, asyncio.TimeoutError):
                try:
                    proc.kill()
                    await proc.wait()
                except ProcessLookupError:
                    pass

    async def stop(self) -> None:
        """Terminate the internal rclone serve http subprocess and close the HTTP client."""
        async with self._lock:
            await self._stop_proc_unlocked()
            if self._http_client is not None and not self._http_client.is_closed:
                await self._http_client.aclose()
                self._http_client = None

    async def restart_if_needed(self) -> None:
        """Stop an active rclone serve process if the configured rclone_remote changed."""
        async with self._lock:
            if self._proc is not None and self._remote_root != settings.rclone_remote:
                logger.info(
                    "rclone_remote changed (%s -> %s); stopping internal stream server",
                    self._remote_root,
                    settings.rclone_remote,
                )
                await self._stop_proc_unlocked()

    async def ensure_running(self) -> int:
        """Lazily start rclone serve http bound to 127.0.0.1 on an ephemeral port."""
        async with self._lock:
            remote_root = settings.rclone_remote
            if not remote_root:
                raise ValueError("rclone remote is not configured")

            if (
                self._proc is not None
                and self._proc.returncode is None
                and self._port is not None
                and self._remote_root == remote_root
            ):
                return self._port

            await self._stop_proc_unlocked()
            port = _pick_free_localhost_port()
            cmd = [
                "rclone",
                "serve",
                "http",
                remote_root,
                "--addr",
                f"127.0.0.1:{port}",
                "--read-only",
                "--vfs-cache-mode",
                "minimal",
                "--dir-cache-time",
                "5m",
                "--no-modtime",
            ]
            if settings.rclone_config_path.is_file():
                cmd.extend(["--config", str(settings.rclone_config_path)])

            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )

            deadline = time.monotonic() + 10.0
            ready = False
            while time.monotonic() < deadline:
                if proc.returncode is not None:
                    err_bytes = await proc.stderr.read() if proc.stderr else b""
                    err_msg = err_bytes.decode("utf-8", errors="replace").strip()
                    raise RuntimeError(
                        f"rclone serve http exited prematurely ({proc.returncode}): {err_msg or 'unknown error'}"
                    )
                try:
                    _, writer = await asyncio.open_connection("127.0.0.1", port)
                    writer.close()
                    await writer.wait_closed()
                    ready = True
                    break
                except OSError:
                    await asyncio.sleep(0.05)

            if not ready:
                try:
                    proc.kill()
                    await proc.wait()
                except ProcessLookupError:
                    pass
                raise RuntimeError(f"Timed out waiting for rclone serve http on 127.0.0.1:{port}")

            self._proc = proc
            self._port = port
            self._remote_root = remote_root
            logger.info("Started internal rclone serve http for %s on 127.0.0.1:%d", remote_root, port)
            return port

    def create_stream_token(
        self,
        remote_rel_path: str,
        *,
        session_epoch: str,
        ttl_hours: int | None = None,
    ) -> str:
        validated_rel = validate_stream_rel_path(remote_rel_path)
        effective_hours = max(1, ttl_hours if ttl_hours is not None else settings.stream_token_ttl_hours)
        payload = {
            "p": validated_rel,
            "exp": int(time.time()) + (effective_hours * 3600),
            "ep": session_epoch,
        }
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        payload_b64 = base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
        return f"{payload_b64}.{_sign_stream_payload(payload_b64)}"

    def verify_stream_token(self, token: str | None, *, expected_epoch: str) -> str:
        if not token or "." not in token:
            raise StreamTokenInvalidError("Invalid stream token")
        payload_b64, sig_b64 = token.split(".", 1)
        if not hmac.compare_digest(_sign_stream_payload(payload_b64), sig_b64):
            raise StreamTokenInvalidError("Invalid stream token signature")
        try:
            padded = payload_b64 + ("=" * (-len(payload_b64) % 4))
            data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
            rel_path = str(data.get("p") or "")
            exp = float(data.get("exp", 0))
            epoch = str(data.get("ep", "0"))
        except Exception as exc:
            raise StreamTokenInvalidError("Malformed stream token") from exc

        if not hmac.compare_digest(epoch, expected_epoch):
            raise StreamTokenInvalidError("Stream token revoked")
        if time.time() >= exp:
            raise StreamTokenExpiredError("Stream token expired")
        try:
            return validate_stream_rel_path(rel_path)
        except ValueError as exc:
            raise StreamTokenInvalidError(str(exc)) from exc

    async def get_stream_info(
        self,
        *,
        remote_path: str,
        base_url: str,
        session_epoch: str,
    ) -> dict[str, Any]:
        validated_remote = self._c.rclone.validate_remote_child_path(remote_path)
        remote_root = settings.rclone_remote.rstrip("/")
        folder_rel = validated_remote[len(remote_root) + 1 :]
        folder_name = validated_remote.rsplit("/", 1)[-1]
        is_tv_folder = folder_rel.startswith("Shows/")

        all_files = await self._c.rclone.list_remote_files(validated_remote)
        video_entries = [
            f
            for f in all_files
            if Path(str(f.get("Name", ""))).suffix.lower() in VIDEO_EXTENSIONS
            and int(f.get("Size", 0) or 0) > 0
        ]
        if not video_entries:
            raise ValueError(f"No video files found in '{folder_name}'")

        video_entries.sort(key=lambda f: natural_sort_key(str(f.get("Path") or f.get("Name") or "")))

        clean_base = base_url.rstrip("/")
        files: list[dict[str, Any]] = []
        for entry in video_entries:
            inner_rel = str(entry.get("Path") or entry.get("Name") or "").replace("\\", "/").lstrip("/")
            fname = Path(inner_rel).name
            remote_rel_path = f"{folder_rel}/{inner_rel}"
            token = self.create_stream_token(remote_rel_path, session_epoch=session_epoch)
            stream_url = f"{clean_base}/api/stream/{token}/{quote(fname, safe='')}"
            iina_url = f"iina://weblink?url={quote(stream_url, safe='')}"
            files.append(
                {
                    "name": inner_rel,
                    "filename": fname,
                    "size": int(entry.get("Size", 0) or 0),
                    "stream_url": stream_url,
                    "iina_url": iina_url,
                }
            )

        playlist_url = f"{clean_base}/api/drive/playlist.m3u?{urlencode({'remote_path': validated_remote})}"
        return {
            "title": clean_display_title(folder_name),
            "folder_name": folder_name,
            "is_series": is_tv_folder or len(files) > 1,
            "files": files,
            "playlist_url": playlist_url,
        }

    @staticmethod
    def build_m3u_playlist(stream_info: dict[str, Any]) -> str:
        lines = ["#EXTM3U"]
        for f in stream_info.get("files", []):
            display_name = str(f.get("name") or f.get("filename") or "Stream").replace("\r", " ").replace("\n", " ")
            lines.append(f"#EXTINF:-1,{display_name}")
            lines.append(str(f["stream_url"]))
        return "\n".join(lines) + "\n"

    async def open_upstream_stream(
        self,
        *,
        method: str,
        remote_rel_path: str,
        range_header: str | None = None,
    ) -> tuple[int, dict[str, str], AsyncIterator[bytes]]:
        port = await self.ensure_running()
        encoded_rel = "/".join(quote(part, safe="") for part in remote_rel_path.split("/"))
        upstream_url = f"http://127.0.0.1:{port}/{encoded_rel}"
        req_headers: dict[str, str] = {}
        if range_header:
            req_headers["Range"] = range_header

        client = self._get_http_client()
        req = client.build_request(method.upper(), upstream_url, headers=req_headers)
        resp = await client.send(req, stream=True)

        passthrough_headers: dict[str, str] = {}
        for h_name in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges"):
            h_val = resp.headers.get(h_name)
            if h_val:
                passthrough_headers[h_name] = h_val

        ctype = passthrough_headers.get("Content-Type", "").lower()
        if not ctype or ctype == "application/octet-stream":
            guessed, _ = mimetypes.guess_type(remote_rel_path)
            if guessed:
                passthrough_headers["Content-Type"] = guessed
            elif remote_rel_path.lower().endswith(".mkv"):
                passthrough_headers["Content-Type"] = "video/x-matroska"

        if "Accept-Ranges" not in passthrough_headers:
            passthrough_headers["Accept-Ranges"] = "bytes"

        if method.upper() == "HEAD":
            await resp.aclose()

            async def _empty_iter() -> AsyncIterator[bytes]:
                if False:
                    yield b""

            return resp.status_code, passthrough_headers, _empty_iter()

        async def _body_iter() -> AsyncIterator[bytes]:
            try:
                async for chunk in resp.aiter_bytes(chunk_size=65536):
                    yield chunk
            finally:
                await resp.aclose()

        return resp.status_code, passthrough_headers, _body_iter()
