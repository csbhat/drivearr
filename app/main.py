from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import re
import shutil
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .config import MEDIA_TYPE_MAP, hash_password, settings
from .db import Database
from .jellyfin_client import JellyfinClient
from .notifier import is_notification_configured, send_notification
from .poster_service import PosterService, is_valid_cache_key, validate_artwork_rel
from .rclone_client import RcloneClient
from .rclone_config_router import router as rclone_config_router
from .rclone_config_router import set_config_updated_callback
from .rotator_service import RotatorService
from .services.export_service import RemoteVideoMismatchError
from .services.stream_service import (
    StreamTokenExpiredError,
    StreamTokenInvalidError,
    sanitize_playlist_filename,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("drivearr")

db = Database(settings.db_path)
settings.bind_db(db)
migrated_paths = db.migrate_library_paths_if_needed(settings.local_library_root)
if migrated_paths:
    logger.info("Remapped %d legacy local library path(s) to %s", migrated_paths, settings.local_library_root)

rclone_client = RcloneClient(db)
jellyfin_client = JellyfinClient(db)
poster_service = PosterService(db, rclone_client, jellyfin_client)
rotator = RotatorService(db, rclone_client, jellyfin_client, poster_service)
scheduler = AsyncIOScheduler(timezone=settings.timezone)

STATIC_DIR = Path(__file__).parent / "static"


def _compute_asset_version() -> str:
    h = hashlib.sha256()
    for fname in ("styles.css", "app.js", "index.html", "login.html", "logo.svg"):
        fpath = STATIC_DIR / fname
        if fpath.is_file():
            h.update(fpath.read_bytes())
    js_dir = STATIC_DIR / "js"
    if js_dir.is_dir():
        for fpath in sorted(js_dir.glob("*.js")):
            if fpath.is_file():
                h.update(fpath.read_bytes())
    return h.hexdigest()[:12]


_ASSET_VERSION = _compute_asset_version()


def _render_static_html(filename: str) -> HTMLResponse:
    html = (STATIC_DIR / filename).read_text(encoding="utf-8")
    html = html.replace("?v=1", f"?v={_ASSET_VERSION}")
    return HTMLResponse(content=html, headers={"Cache-Control": "no-cache, must-revalidate"})


SESSION_COOKIE_NAME = "drivearr_session"
REMEMBER_TTL_SECONDS = 30 * 86400
SESSION_TTL_SECONDS = 86400
PUBLIC_PATHS = frozenset(
    {
        "/login",
        "/api/login",
        "/api/logout",
        "/api/auth/status",
        "/api/health",
        "/static/styles.css",
        "/static/logo.svg",
        "/favicon.ico",
        "/favicon.png",
        "/favicon.svg",
        "/apple-touch-icon.png",
    }
)


def _sign_session_payload(payload_b64: str) -> str:
    digest = hmac.new(
        settings.session_secret.encode("utf-8"),
        payload_b64.encode("ascii"),
        hashlib.sha256,
    ).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _request_base_url(request: Request) -> str:
    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    if proto not in {"http", "https"}:
        proto = request.url.scheme.lower() or "http"
    host = (
        request.headers.get("x-forwarded-host", "").split(",")[0].strip()
        or request.headers.get("host", "").strip()
    )
    if host:
        return f"{proto}://{host}".rstrip("/")
    return str(request.base_url).rstrip("/")


def _session_epoch() -> str:
    return db.get_setting("session_epoch", "0")


def _should_use_secure_cookie(request: Request) -> bool:
    mode = settings.session_cookie_secure
    if mode == "true":
        return True
    if mode == "false":
        return False
    forwarded_proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    if forwarded_proto == "https":
        return True
    return request.url.scheme.lower() == "https"


def _create_session_token(username: str, ttl_seconds: int) -> str:
    payload = {"u": username, "exp": int(time.time()) + ttl_seconds, "ep": _session_epoch()}
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    payload_b64 = base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
    return f"{payload_b64}.{_sign_session_payload(payload_b64)}"


def _verify_session_token(token: str | None) -> str | None:
    if not token or "." not in token:
        return None
    payload_b64, sig_b64 = token.split(".", 1)
    expected_sig = _sign_session_payload(payload_b64)
    if not hmac.compare_digest(expected_sig, sig_b64):
        return None
    try:
        padded = payload_b64 + ("=" * (-len(payload_b64) % 4))
        data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        exp = float(data.get("exp", 0))
        username = str(data.get("u", ""))
        epoch = str(data.get("ep", "0"))
    except Exception:
        return None
    if time.time() >= exp:
        return None
    if not hmac.compare_digest(epoch, _session_epoch()):
        return None
    if not hmac.compare_digest(username, settings.admin_username):
        return None
    return settings.admin_username


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.mark_interrupted_jobs()
    interval_minutes = max(1, settings.expiry_check_interval_minutes)
    scheduler.add_job(
        rotator.run_expiry_cycle,
        trigger=IntervalTrigger(minutes=interval_minutes, timezone=settings.timezone),
        id="expiry_check",
        replace_existing=True,
    )
    scheduler.add_job(
        rotator.sync_leaving_soon,
        trigger=CronTrigger(hour="*/6", minute=15, timezone=settings.timezone),
        id="periodic_leaving_soon_sync",
        replace_existing=True,
    )
    scheduler.start()
    expiry_job = scheduler.get_job("expiry_check")
    next_run = (
        expiry_job.next_run_time.isoformat()
        if expiry_job and expiry_job.next_run_time
        else "unknown"
    )
    logger.info(
        "Scheduler started (expiry check every %d min %s; next run: %s)",
        interval_minutes,
        settings.timezone,
        next_run,
    )
    rotator._spawn(rotator.sync_leaving_soon())
    yield
    scheduler.shutdown(wait=False)
    await rotator.stream.stop()
    db.close()


app = FastAPI(title="Drivearr", version="1.0.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
set_config_updated_callback(rclone_client.invalidate_cache)
app.include_router(rclone_config_router)


@app.middleware("http")
async def auth_and_cache_middleware(request: Request, call_next):
    path = request.url.path
    if settings.auth_enabled and path not in PUBLIC_PATHS and not path.startswith("/api/stream/"):
        user = _verify_session_token(request.cookies.get(SESSION_COOKIE_NAME))
        if not user:
            if path.startswith("/api/"):
                return JSONResponse(
                    status_code=401,
                    content={"detail": "Authentication required"},
                )
            return RedirectResponse(url="/login", status_code=302)

    response = await call_next(request)
    if path in ("/", "/login") or path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache, must-revalidate"
    return response


class LoginRequest(BaseModel):
    username: str = ""
    password: str = ""
    remember_me: bool = False


class ImportRequest(BaseModel):
    remote_path: str
    media_type: Literal["movie", "tv"]
    title: str | None = None
    ttl_days: int | None = Field(default=None, ge=1, le=3650)
    expires_at: str | None = None
    pinned: bool = False


class AdoptRequest(ImportRequest):
    local_folder_name: str


class ExtendRequest(BaseModel):
    days: int | None = Field(default=None, ge=1, le=3650)
    expires_at: str | None = None


class SetExpiryRequest(BaseModel):
    days_left: float | None = Field(default=None, gt=0, le=3650)
    expires_at: str | None = None


class PinRequest(BaseModel):
    pinned: bool


class SettingsUpdateRequest(BaseModel):
    # Connections
    rclone_remote: str | None = None
    rclone_remote_subpaths: dict[str, str] | None = None
    jellyfin_url: str | None = None
    jellyfin_public_url: str | None = None
    jellyfin_lan_url: str | None = None
    jellyfin_library_root: str | None = None
    jellyfin_user_id: str | None = None
    jellyfin_api_key: str | None = None
    clear_jellyfin_api_key: bool = False
    tmdb_api_key: str | None = None
    clear_tmdb_api_key: bool = False
    # Rotation & Storage
    leaving_soon_collection: str | None = None
    leaving_soon_days: int | None = Field(default=None, ge=1, le=3650)
    watched_auto_shorten_days: int | None = Field(default=None, ge=0, le=3650)
    min_free_disk_gib: float | None = Field(default=None, ge=0.0, le=1000000.0)
    auto_evict_on_low_disk: bool | None = None
    expiry_check_interval_minutes: int | None = Field(default=None, ge=1, le=10080)
    max_concurrent_jobs: int | None = Field(default=None, ge=1, le=16)
    rclone_bwlimit: str | None = None
    catalog_cache_ttl_seconds: int | None = Field(default=None, ge=10, le=86400)
    # Notifications
    webhook_url: str | None = None
    clear_webhook_url: bool = False
    telegram_bot_token: str | None = None
    clear_telegram_bot_token: bool = False
    telegram_chat_id: str | None = None
    # Authentication
    auth_enabled: bool | None = None
    admin_username: str | None = None
    new_password: str | None = None


class JellyfinTestRequest(BaseModel):
    jellyfin_url: str | None = None
    jellyfin_api_key: str | None = None


class RcloneTestRequest(BaseModel):
    rclone_remote: str


class BwLimitUpdateRequest(BaseModel):
    bwlimit: str


_BW_SINGLE_RE = re.compile(
    r"^(?:off|\d+(?:\.\d+)?[bkmgpt](?:i?b)?(?::\d+(?:\.\d+)?[bkmgpt](?:i?b)?)?)$",
    re.IGNORECASE,
)
_BW_TIMETABLE_SEG_RE = re.compile(
    r"^(?:[01]\d|2[0-3]):[0-5]\d,(?:off|\d+(?:\.\d+)?[bkmgpt](?:i?b)?(?::\d+(?:\.\d+)?[bkmgpt](?:i?b)?)?)$",
    re.IGNORECASE,
)


_LAN_IPV4_NETWORKS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("127.0.0.0/8"),
)


def _sanitize_public_jellyfin_url(raw: str) -> str:
    cleaned = (raw or "").strip()
    if not cleaned:
        return ""
    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not parsed.hostname:
        return ""
    host = parsed.hostname.strip()
    try:
        ip_obj = ipaddress.ip_address(host)
        host_part = f"[{ip_obj}]" if isinstance(ip_obj, ipaddress.IPv6Address) else str(ip_obj)
    except ValueError:
        host_part = host
    try:
        port = parsed.port
    except ValueError:
        return ""
    netloc = f"{host_part}:{port}" if port is not None else host_part
    path = parsed.path.rstrip("/")
    return f"{scheme}://{netloc}{path}"


def _is_browser_reachable_lan_url(raw: str) -> bool:
    cleaned = (raw or "").strip()
    if not cleaned:
        return False
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return False
    host = parsed.hostname.strip().lower().rstrip(".")
    if not host:
        return False
    if host == "localhost" or host.endswith(".local"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if ip.is_unspecified:
        return False
    if isinstance(ip, ipaddress.IPv4Address):
        return any(ip in net for net in _LAN_IPV4_NETWORKS)
    return ip.is_loopback or ip.is_link_local or ip.is_private


def _resolve_jellyfin_lan_url() -> str:
    explicit = _sanitize_public_jellyfin_url(settings.jellyfin_lan_url)
    if explicit:
        return explicit
    if _is_browser_reachable_lan_url(settings.jellyfin_url):
        return _sanitize_public_jellyfin_url(settings.jellyfin_url)
    return ""


def _validate_http_url(raw: str, field_name: str, *, strip_trailing_slash: bool = True) -> str:
    cleaned = raw.strip()
    if strip_trailing_slash:
        cleaned = cleaned.rstrip("/")
    if not cleaned:
        return ""
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise HTTPException(
            status_code=400,
            detail=f"{field_name} must be a valid http:// or https:// URL",
        )
    return cleaned


def _validate_bwlimit(raw: str) -> str:
    cleaned = " ".join((raw or "").strip().split())
    if not cleaned or cleaned.lower() == "off":
        return "off"
    parts = cleaned.split(" ")
    if len(parts) == 1 and _BW_SINGLE_RE.match(parts[0]):
        return cleaned
    if all(_BW_TIMETABLE_SEG_RE.match(p) for p in parts):
        return cleaned
    raise ValueError(
        "Invalid bwlimit format (use 'off', a rate like '4M' or '8M:4M', or a timetable like '08:00,4M 23:00,off')"
    )


class ExportRequest(BaseModel):
    local_folder_name: str
    media_type: Literal["movie", "tv"]
    post_action: Literal["keep_local", "keep_rotation", "delete_local"] = "keep_local"
    ttl_days: int | None = Field(default=None, ge=1, le=3650)
    expires_at: str | None = None
    pinned: bool = False
    conflict_mode: Literal["separate", "replace", "link"] = "separate"
    target_drive_folder: str | None = None
    replace_remote_folder: str | None = None
    allow_remote_video_mismatch: bool = False


class RenameCatalogRequest(BaseModel):
    media_type: Literal["movie", "tv"]
    old_folder_name: str
    new_folder_name: str


class DeleteCatalogRequest(BaseModel):
    media_type: Literal["movie", "tv"]
    folder_name: str


class RefreshMetadataRequest(BaseModel):
    media_type: Literal["all", "movie", "tv"] = "all"
    folder_name: str | None = None
    title: str | None = None
    year: int | None = None


@app.get("/")
async def index() -> HTMLResponse:
    return _render_static_html("index.html")


@app.get("/login")
async def login_page(request: Request) -> Response:
    if not settings.auth_enabled or _verify_session_token(request.cookies.get(SESSION_COOKIE_NAME)):
        return RedirectResponse(url="/", status_code=302)
    return _render_static_html("login.html")


@app.get("/api/auth/status")
async def auth_status(request: Request) -> dict:
    if not settings.auth_enabled:
        return {"auth_enabled": False, "authenticated": True, "username": None}
    user = _verify_session_token(request.cookies.get(SESSION_COOKIE_NAME))
    return {
        "auth_enabled": True,
        "authenticated": bool(user),
        "username": user,
    }


@app.post("/api/login")
async def login(payload: LoginRequest, request: Request) -> Response:
    if not settings.auth_enabled:
        return JSONResponse({"ok": True, "auth_enabled": False, "username": settings.admin_username})

    if not settings.verify_login(payload.username, payload.password):
        await asyncio.sleep(0.3)
        raise HTTPException(status_code=401, detail="Invalid username or password")

    ttl = REMEMBER_TTL_SECONDS if payload.remember_me else SESSION_TTL_SECONDS
    token = _create_session_token(settings.admin_username, ttl)
    resp = JSONResponse({"ok": True, "username": settings.admin_username, "remember_me": payload.remember_me})
    resp.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=REMEMBER_TTL_SECONDS if payload.remember_me else None,
        httponly=True,
        samesite="lax",
        secure=_should_use_secure_cookie(request),
        path="/",
    )
    return resp


@app.post("/api/logout")
async def logout(request: Request) -> Response:
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(
        key=SESSION_COOKIE_NAME,
        path="/",
        samesite="lax",
        httponly=True,
        secure=_should_use_secure_cookie(request),
    )
    return resp


@app.get("/api/health")
async def get_health(deep: bool = Query(default=False)) -> dict:
    try:
        if not await db.arun(db.check_ok):
            raise RuntimeError("SQLite check failed")
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Database unavailable: {exc}") from exc

    library_path = settings.local_library_root
    usage = shutil.disk_usage(library_path if library_path.exists() else "/")
    jf_configured = jellyfin_client.is_configured()
    if deep:
        jf_status = await jellyfin_client.test_connection()
    else:
        jf_status = {
            "url": jellyfin_client.base_url,
            "configured": jf_configured,
            "reachable": None,
            "authenticated": None,
            "server_id": None,
            "server_name": None,
            "version": None,
            "error": None if jf_configured else "Jellyfin API key not configured",
        }
    expiry_job = scheduler.get_job("expiry_check")
    active = await db.arun(db.list_rotations, ("queued", "importing", "active", "removing"))
    exporting_rows = await db.arun(db.list_exports, ("queued", "exporting"))
    rclone_cfg_exists = settings.rclone_config_path.is_file()
    remote_provider, remote_provider_short = await rclone_client.get_remote_provider_info()
    return {
        "status": "ok",
        "rclone_remote": settings.rclone_remote,
        "remote_provider": remote_provider,
        "remote_provider_short": remote_provider_short,
        "rclone_config_exists": rclone_cfg_exists,
        "rclone_configured": bool(settings.rclone_remote and rclone_cfg_exists),
        "local_library_root": str(library_path),
        "jellyfin_public_url": settings.jellyfin_public_url,
        "jellyfin_lan_url": _resolve_jellyfin_lan_url(),
        "jellyfin_library_root": settings.jellyfin_library_root,
        "leaving_soon_collection": settings.leaving_soon_collection,
        "leaving_soon_days": settings.leaving_soon_days,
        "tmdb_configured": bool(settings.tmdb_api_key),
        "notifications_configured": is_notification_configured(),
        "auth_enabled": settings.auth_enabled,
        "disk": {
            "path": str(library_path),
            "total_bytes": usage.total,
            "used_bytes": usage.used,
            "free_bytes": usage.free,
            "min_free_gib": settings.min_free_disk_gib,
            "min_free_bytes": int(max(0.0, settings.min_free_disk_gib) * (1024 ** 3)),
            "low_disk": settings.min_free_disk_gib > 0 and usage.free < int(settings.min_free_disk_gib * (1024 ** 3)),
            "auto_evict_on_low_disk": settings.auto_evict_on_low_disk,
        },
        "jellyfin": jf_status,
        "next_expiry_run": (
            expiry_job.next_run_time.isoformat() if expiry_job and expiry_job.next_run_time else None
        ),
        "active_count": sum(1 for r in active if r["status"] == "active"),
        "importing_count": sum(1 for r in active if r["status"] in ("queued", "importing")),
        "exporting_count": len(exporting_rows),
        "last_leaving_soon_sync": rotator._last_sync_result,
    }


@app.get("/api/local-library")
async def get_local_library(
    media_type: Literal["all", "movie", "tv"] = Query(default="all"),
    q: str = Query(default=""),
    refresh: bool = Query(default=False),
) -> dict:
    try:
        items = await rotator.get_local_library(media_type=media_type, query=q, force_refresh=refresh)
        return {"items": items, "count": len(items)}
    except Exception as exc:
        logger.exception("Local library scan failed")
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/api/exports")
async def list_exports() -> dict:
    rows = await db.arun(db.list_exports)
    return {"items": [rotator.enrich_export(r) for r in rows], "count": len(rows)}


@app.post("/api/exports")
@app.post("/api/export")
async def start_export(payload: ExportRequest) -> Response:
    try:
        item = await rotator.start_export(
            local_folder_name=payload.local_folder_name,
            media_type=payload.media_type,
            post_action=payload.post_action,
            ttl_days=payload.ttl_days,
            expires_at=payload.expires_at,
            pinned=payload.pinned,
            conflict_mode=payload.conflict_mode,
            target_drive_folder=payload.target_drive_folder,
            replace_remote_folder=payload.replace_remote_folder,
            allow_remote_video_mismatch=payload.allow_remote_video_mismatch,
        )
        return JSONResponse({"item": item})
    except RemoteVideoMismatchError as exc:
        return JSONResponse(
            status_code=409,
            content={
                "code": "remote_video_mismatch",
                "detail": exc.detail,
                "local_videos": exc.local_videos,
                "remote_videos": exc.remote_videos,
            },
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Failed to start export")
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get("/api/catalog")
async def get_catalog(
    media_type: Literal["all", "movie", "tv"] = Query(default="all"),
    q: str = Query(default=""),
    refresh: bool = Query(default=False),
) -> dict:
    try:
        items = await rotator.get_catalog(media_type=media_type, query=q, force_refresh=refresh)
        return {"items": items, "count": len(items)}
    except Exception as exc:
        logger.exception("Catalog fetch failed")
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/catalog/rename")
async def rename_catalog_folder(payload: RenameCatalogRequest) -> dict:
    try:
        return await rotator.rename_catalog_folder(
            media_type=payload.media_type,
            old_folder_name=payload.old_folder_name,
            new_folder_name=payload.new_folder_name,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Failed to rename Drive folder")
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/api/catalog/delete")
async def delete_catalog_folder(payload: DeleteCatalogRequest) -> dict:
    try:
        return await rotator.delete_catalog_folder(
            media_type=payload.media_type,
            folder_name=payload.folder_name,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Failed to delete Drive folder")
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get("/api/drive/stream-info")
async def get_drive_stream_info(
    request: Request,
    remote_path: str = Query(...),
) -> dict:
    try:
        epoch = await db.arun(_session_epoch)
        return await rotator.stream.get_stream_info(
            remote_path=remote_path,
            base_url=_request_base_url(request),
            session_epoch=epoch,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Failed to build Drive stream info")
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/api/drive/playlist.m3u")
async def get_drive_playlist(
    request: Request,
    remote_path: str = Query(...),
) -> Response:
    try:
        epoch = await db.arun(_session_epoch)
        info = await rotator.stream.get_stream_info(
            remote_path=remote_path,
            base_url=_request_base_url(request),
            session_epoch=epoch,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Failed to generate Drive M3U playlist")
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    m3u_content = rotator.stream.build_m3u_playlist(info)
    safe_name = sanitize_playlist_filename(info.get("title") or info.get("folder_name") or "playlist")
    return Response(
        content=m3u_content,
        media_type="audio/x-mpegurl",
        headers={
            "Content-Disposition": f'attachment; filename="{safe_name}.m3u"',
            "Cache-Control": "no-store",
        },
    )


@app.api_route("/api/stream/{token}/{filename}", methods=["GET", "HEAD"])
async def stream_remote_file(token: str, filename: str, request: Request) -> Response:
    try:
        epoch = await db.arun(_session_epoch)
        remote_rel_path = rotator.stream.verify_stream_token(token, expected_epoch=epoch)
    except StreamTokenExpiredError as exc:
        raise HTTPException(status_code=410, detail=str(exc)) from exc
    except StreamTokenInvalidError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc

    try:
        status_code, headers, body_iter = await rotator.stream.open_upstream_stream(
            method=request.method,
            remote_rel_path=remote_rel_path,
            range_header=request.headers.get("range"),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.warning("Upstream stream error for %s: %s", remote_rel_path, exc)
        raise HTTPException(status_code=502, detail="Upstream stream unavailable") from exc

    if request.method.upper() == "HEAD":
        return Response(status_code=status_code, headers=headers)
    return StreamingResponse(body_iter, status_code=status_code, headers=headers)


@app.post("/api/metadata/refresh")
async def refresh_metadata(payload: RefreshMetadataRequest) -> dict:
    try:
        if not payload.folder_name:
            count = await rotator.refresh_all_metadata(media_type=payload.media_type)
            return {"count": count, "message": f"Refreshed metadata for {count} items"}

        if payload.media_type not in ("movie", "tv"):
            raise HTTPException(status_code=400, detail="media_type must be 'movie' or 'tv' when refreshing a specific item")

        item = await rotator.refresh_item_metadata(
            media_type=payload.media_type,
            folder_name=payload.folder_name,
            title=payload.title,
            year=payload.year,
        )
        return {"item": item}
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Failed to refresh TMDB metadata")
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get("/api/posters/{cache_key}")
async def get_poster(
    cache_key: str,
    media_type: Literal["movie", "tv"] | None = Query(default=None),
    folder_name: str | None = Query(default=None),
    local_path: str | None = Query(default=None),
    remote_path: str | None = Query(default=None),
    artwork_rel: str | None = Query(default=None),
):
    """Serve cached poster image from /config/posters/ or resolve lazily from Jellyfin/local/Drive."""
    if not is_valid_cache_key(cache_key):
        raise HTTPException(status_code=400, detail="Invalid poster cache key")
    try:
        safe_artwork_rel = validate_artwork_rel(artwork_rel)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    meta = await db.arun(db.get_media_metadata, cache_key)
    cached_file = poster_service.resolve_cached_file(meta)
    if cached_file is None:
        eff_type = "tv" if cache_key.startswith("tv_") else "movie"
        eff_folder = folder_name or (meta["folder_name"] if meta else None)
        if eff_type and eff_folder:
            safe_local: Path | None = None
            safe_remote: str | None = None
            try:
                if local_path:
                    safe_local = rotator._assert_safe_library_child(Path(local_path), eff_type)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            if remote_path:
                try:
                    safe_remote = rotator._validate_remote_path(remote_path, eff_type)
                except ValueError:
                    safe_remote = None

            jf_subdir = f"{settings.jellyfin_library_root}/{MEDIA_TYPE_MAP[eff_type]['local_subdir']}"
            jf_paths = [f"{jf_subdir}/{eff_folder}"]
            if safe_local:
                jf_paths.append(f"{jf_subdir}/{safe_local.name}")
            resolved_meta = await poster_service.ensure_cached(
                media_type=eff_type,
                folder_name=eff_folder,
                local_path=safe_local,
                remote_path=safe_remote,
                jellyfin_paths=jf_paths,
                artwork_rel=safe_artwork_rel,
            )
            cached_file = poster_service.resolve_cached_file(resolved_meta)

    if cached_file is None:
        raise HTTPException(status_code=404, detail="Poster not found")

    return FileResponse(
        cached_file,
        headers={"Cache-Control": "no-cache, must-revalidate"},
    )


@app.get("/api/rotations")
async def list_rotations(include_history: bool = Query(default=False)) -> dict:
    statuses = None if include_history else ("queued", "importing", "active", "removing", "failed", "cancelled")
    rows = await db.arun(db.list_rotations, statuses)
    jf_items = await jellyfin_client.get_library_index()
    meta_maps = await db.arun(rotator.catalog.metadata_lookup_maps)
    enriched = await asyncio.to_thread(
        lambda: [
            rotator.enrich_rotation(r, jf_items=jf_items, meta_maps=meta_maps)
            for r in rows
        ]
    )
    return {"items": enriched, "count": len(enriched)}


@app.get("/api/rotations/{rotation_id}")
async def get_rotation_status(rotation_id: int) -> dict:
    row = await db.arun(db.get_rotation, rotation_id)
    if not row:
        raise HTTPException(status_code=404, detail="Rotation item not found")
    return {"item": await asyncio.to_thread(rotator.enrich_rotation, row)}


@app.get("/api/jobs")
async def list_jobs(
    ids: str = Query(default=""),
    export_ids: str = Query(default=""),
) -> dict:
    """Lightweight polling endpoint returning only active/tracked rotation and export job progress."""
    tracked_ids = [int(p.strip()) for p in ids.split(",") if p.strip().isdigit()]
    tracked_export_ids = [int(p.strip()) for p in export_ids.split(",") if p.strip().isdigit()]

    rows = await db.arun(db.list_jobs, tracked_ids or None)
    items = []
    for r in rows:
        enriched = rotator.enrich_rotation(r)
        items.append(
            {
                "kind": "rotation",
                "id": enriched["id"],
                "remote_path": enriched["remote_path"],
                "status": enriched["status"],
                "size_bytes": enriched["size_bytes"],
                "progress_text": enriched["progress_text"],
                "progress": enriched["progress"],
                "last_error": enriched["last_error"],
            }
        )

    exp_rows = await db.arun(db.list_export_jobs, tracked_export_ids or None)
    export_items = []
    for er in exp_rows:
        enriched_exp = rotator.enrich_export(er)
        export_items.append(
            {
                "kind": "export",
                "id": enriched_exp["id"],
                "local_path": enriched_exp["local_path"],
                "remote_path": enriched_exp["remote_path"],
                "post_action": enriched_exp["post_action"],
                "status": enriched_exp["status"],
                "size_bytes": enriched_exp["size_bytes"],
                "progress_text": enriched_exp["progress_text"],
                "progress": enriched_exp["progress"],
                "verified_remote": enriched_exp["verified_remote"],
                "last_error": enriched_exp["last_error"],
            }
        )

    return {"items": items, "export_items": export_items}


@app.post("/api/jobs/{job_id}/cancel")
async def cancel_job(
    job_id: str,
    kind: Literal["rotation", "export"] | None = Query(default=None),
) -> dict:
    try:
        return await rotator.cancel_job(job_id, kind=kind)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/jobs/{job_id}/retry")
async def retry_job(
    job_id: str,
    kind: Literal["rotation", "export"] | None = Query(default=None),
) -> dict:
    try:
        return await rotator.retry_job(job_id, kind=kind)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/rotations/import")
async def import_title(payload: ImportRequest) -> dict:
    try:
        item = await rotator.start_import(
            remote_path=payload.remote_path,
            media_type=payload.media_type,
            title=payload.title,
            ttl_days=payload.ttl_days,
            expires_at=payload.expires_at,
            pinned=payload.pinned,
        )
        return {"item": item}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Failed to start import")
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/api/rotations/adopt")
async def adopt_title(payload: AdoptRequest) -> dict:
    try:
        item = await rotator.adopt_existing(
            remote_path=payload.remote_path,
            media_type=payload.media_type,
            local_folder_name=payload.local_folder_name,
            title=payload.title,
            ttl_days=payload.ttl_days,
            expires_at=payload.expires_at,
            pinned=payload.pinned,
        )
        return {"item": item}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Failed to adopt local folder")
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/api/rotations/{rotation_id}/extend")
async def extend_rotation(rotation_id: int, payload: ExtendRequest) -> dict:
    try:
        item = await rotator.extend_rotation(
            rotation_id,
            days=payload.days,
            expires_at=payload.expires_at,
        )
        return {"item": item}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/rotations/{rotation_id}/expiry")
async def set_rotation_expiry(rotation_id: int, payload: SetExpiryRequest) -> dict:
    try:
        item = await rotator.set_expiry(
            rotation_id,
            days_left=payload.days_left,
            expires_at=payload.expires_at,
        )
        return {"item": item}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/rotations/{rotation_id}/pin")
async def pin_rotation(rotation_id: int, payload: PinRequest) -> dict:
    try:
        item = await rotator.set_pinned(rotation_id, payload.pinned)
        return {"item": item}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/rotations/{rotation_id}/unmanage")
async def unmanage_rotation(rotation_id: int) -> dict:
    try:
        return await rotator.unmanage_rotation(rotation_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/rotations/{rotation_id}")
async def remove_rotation(rotation_id: int) -> dict:
    try:
        item = await rotator.remove_rotation(rotation_id, is_auto=False)
        return {"item": item}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.delete("/api/rotations/{rotation_id}/history")
async def delete_history_row(rotation_id: int) -> dict:
    """Allow dismissing a failed, cancelled, or already-removed record from the UI list."""
    row = await db.arun(db.get_rotation, rotation_id)
    if not row:
        raise HTTPException(status_code=404, detail="Record not found")
    if row["status"] not in ("failed", "removed", "cancelled"):
        raise HTTPException(status_code=400, detail="Only failed, cancelled, or removed records can be dismissed")
    await db.arun(db.delete_history_row, rotation_id)
    return {"deleted": rotation_id}


@app.post("/api/jobs/run-expiry")
async def trigger_expiry_job() -> dict:
    result = await rotator.run_expiry_cycle()
    return result


@app.post("/api/jobs/sync-leaving-soon")
async def trigger_leaving_soon_sync() -> dict:
    result = await rotator.sync_leaving_soon()
    if result.get("synced"):
        await db.arun(
            db.log_activity,
            level="info",
            event_type="jellyfin",
            title="Synced Leaving Soon collection",
            details=f"+{result.get('added', 0)} / -{result.get('removed', 0)} ({result.get('members', 0)} total)",
        )
    return result


@app.get("/api/activity")
async def list_activity(
    limit: int = Query(default=100, ge=1, le=500),
    event_type: str | None = Query(default=None),
) -> dict:
    items = await db.arun(db.list_activity, limit=limit, event_type=event_type)
    return {"items": items, "count": len(items)}


def _mask_secret(value: str) -> str:
    val = (value or "").strip()
    if not val:
        return ""
    if len(val) > 8:
        return f"{val[:4]}...{val[-4:]}"
    return "configured"


@app.post("/api/notifications/test")
async def test_notification() -> dict:
    configured = is_notification_configured()
    if not configured:
        return {
            "configured": False,
            "sent": False,
            "detail": "Configure Webhook URL or Telegram credentials in Settings -> Notifications",
        }
    sent = await send_notification(
        "Drivearr Test Notification",
        "Webhook / bot notification delivery is active.",
    )
    return {"configured": True, "sent": sent}


@app.get("/api/rclone/remotes")
async def list_rclone_remotes() -> dict:
    return await rclone_client.list_remotes()


@app.post("/api/settings/test-rclone")
async def test_rclone_settings(payload: RcloneTestRequest) -> dict:
    try:
        return await rclone_client.list_remote_dirs(payload.rclone_remote)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/settings/test-jellyfin")
async def test_jellyfin_settings(payload: JellyfinTestRequest | None = None) -> dict:
    url_ovr = payload.jellyfin_url.strip().rstrip("/") if (payload and payload.jellyfin_url is not None and payload.jellyfin_url.strip()) else None
    key_ovr = payload.jellyfin_api_key.strip() if (payload and payload.jellyfin_api_key is not None and payload.jellyfin_api_key.strip()) else None
    jf_status = await jellyfin_client.test_connection(url_override=url_ovr, api_key_override=key_ovr)
    return {"jellyfin_status": jf_status}


def _load_rclone_remote_subpaths() -> dict[str, str]:
    raw = db.get_setting_raw("rclone_remote_subpaths") or ""
    subpaths: dict[str, str] = {}
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                for k, v in parsed.items():
                    if isinstance(k, str) and ":" in k and isinstance(v, str):
                        prefix = f"{k.split(':', 1)[0].strip()}:"
                        if prefix != ":":
                            subpaths[prefix] = v.strip().rstrip("/")
        except json.JSONDecodeError:
            pass
    if settings.rclone_remote and ":" in settings.rclone_remote:
        remote_name, subpath = settings.rclone_remote.split(":", 1)
        if remote_name.strip():
            subpaths[f"{remote_name.strip()}:"] = subpath.strip().rstrip("/")
    return subpaths


@app.get("/api/settings")
async def get_settings() -> dict:
    jf_key = jellyfin_client.get_api_key()
    tmdb_key = settings.tmdb_api_key
    webhook = settings.webhook_url
    tg_token = settings.telegram_bot_token
    jf_status = await jellyfin_client.test_connection()
    rclone_info = await rclone_client.list_remotes()
    remote_provider, remote_provider_short = await rclone_client.get_remote_provider_info()
    subpaths = await db.arun(_load_rclone_remote_subpaths)
    bwlimit_val = await db.arun(db.get_bwlimit, settings.rclone_bwlimit)
    has_pwd = bool(
        await db.arun(db.get_setting_raw, "admin_password_hash") or settings._env_admin_password
    )
    return {
        "rclone_remote": settings.rclone_remote,
        "remote_provider": remote_provider,
        "remote_provider_short": remote_provider_short,
        "rclone_remote_subpaths": subpaths,
        "rclone_config_exists": rclone_info["config_exists"],
        "rclone_config_path": rclone_info["config_path"],
        "rclone_remotes": rclone_info["remotes"],
        "local_library_root": str(settings.local_library_root),
        "jellyfin_url": settings.jellyfin_url,
        "jellyfin_public_url": settings.jellyfin_public_url,
        "jellyfin_lan_url": settings.jellyfin_lan_url,
        "jellyfin_library_root": settings.jellyfin_library_root,
        "jellyfin_user_id": settings.jellyfin_user_id,
        "jellyfin_api_key_masked": _mask_secret(jf_key),
        "jellyfin_configured": bool(jf_key),
        "jellyfin_status": jf_status,
        "tmdb_api_key_masked": _mask_secret(tmdb_key),
        "tmdb_configured": bool(tmdb_key),
        "leaving_soon_collection": settings.leaving_soon_collection,
        "leaving_soon_days": settings.leaving_soon_days,
        "watched_auto_shorten_days": settings.watched_auto_shorten_days,
        "min_free_disk_gib": settings.min_free_disk_gib,
        "auto_evict_on_low_disk": settings.auto_evict_on_low_disk,
        "expiry_check_interval_minutes": settings.expiry_check_interval_minutes,
        "max_concurrent_jobs": settings.max_concurrent_jobs,
        "rclone_bwlimit": bwlimit_val,
        "catalog_cache_ttl_seconds": settings.catalog_cache_ttl_seconds,
        "webhook_url_masked": _mask_secret(webhook),
        "webhook_configured": bool(webhook),
        "telegram_bot_token_masked": _mask_secret(tg_token),
        "telegram_configured": bool(tg_token),
        "telegram_chat_id": settings.telegram_chat_id,
        "notifications_configured": is_notification_configured(),
        "auth_enabled": settings.auth_enabled,
        "admin_username": settings.admin_username,
        "has_password_set": has_pwd,
    }


@app.post("/api/settings")
async def update_settings(payload: SettingsUpdateRequest, request: Request) -> Response:
    updates: dict[str, str] = {}
    prev_remote = settings.rclone_remote
    prev_jf_url = settings.jellyfin_url
    prev_jf_key = jellyfin_client.get_api_key()
    prev_interval = settings.expiry_check_interval_minutes
    auth_changed = False

    if payload.rclone_remote is not None:
        cleaned_remote = payload.rclone_remote.strip().rstrip("/")
        if cleaned_remote and ":" not in cleaned_remote:
            raise HTTPException(status_code=400, detail="rclone_remote must include a remote prefix (e.g. remote:Media)")
        updates["rclone_remote"] = cleaned_remote

    if payload.rclone_remote_subpaths is not None or payload.rclone_remote is not None:
        merged_subpaths = _load_rclone_remote_subpaths()
        if payload.rclone_remote_subpaths is not None:
            for k, v in payload.rclone_remote_subpaths.items():
                if isinstance(k, str) and ":" in k and isinstance(v, str):
                    prefix = f"{k.split(':', 1)[0].strip()}:"
                    if prefix != ":":
                        merged_subpaths[prefix] = v.strip().rstrip("/")
        effective_remote = updates.get("rclone_remote", settings.rclone_remote)
        if effective_remote and ":" in effective_remote:
            r_name, r_sub = effective_remote.split(":", 1)
            if r_name.strip():
                merged_subpaths[f"{r_name.strip()}:"] = r_sub.strip().rstrip("/")
        updates["rclone_remote_subpaths"] = json.dumps(merged_subpaths, separators=(",", ":"))

    if payload.jellyfin_url is not None:
        updates["jellyfin_url"] = _validate_http_url(payload.jellyfin_url, "jellyfin_url")

    if payload.jellyfin_public_url is not None:
        updates["jellyfin_public_url"] = _validate_http_url(payload.jellyfin_public_url, "jellyfin_public_url")

    if payload.jellyfin_lan_url is not None:
        updates["jellyfin_lan_url"] = _validate_http_url(payload.jellyfin_lan_url, "jellyfin_lan_url")

    if payload.jellyfin_library_root is not None:
        cleaned_jroot = payload.jellyfin_library_root.strip().rstrip("/") or "/media"
        updates["jellyfin_library_root"] = cleaned_jroot

    if payload.jellyfin_user_id is not None:
        updates["jellyfin_user_id"] = payload.jellyfin_user_id.strip()

    if payload.clear_jellyfin_api_key:
        updates["jellyfin_api_key"] = ""
    elif payload.jellyfin_api_key is not None and payload.jellyfin_api_key.strip():
        updates["jellyfin_api_key"] = payload.jellyfin_api_key.strip()

    if payload.clear_tmdb_api_key:
        updates["tmdb_api_key"] = ""
    elif payload.tmdb_api_key is not None and payload.tmdb_api_key.strip():
        updates["tmdb_api_key"] = payload.tmdb_api_key.strip()

    if payload.leaving_soon_collection is not None:
        updates["leaving_soon_collection"] = payload.leaving_soon_collection.strip() or "Leaving Soon"
    if payload.leaving_soon_days is not None:
        updates["leaving_soon_days"] = str(payload.leaving_soon_days)
    if payload.watched_auto_shorten_days is not None:
        updates["watched_auto_shorten_days"] = str(payload.watched_auto_shorten_days)
    if payload.min_free_disk_gib is not None:
        updates["min_free_disk_gib"] = str(payload.min_free_disk_gib)
    if payload.auto_evict_on_low_disk is not None:
        updates["auto_evict_on_low_disk"] = "true" if payload.auto_evict_on_low_disk else "false"
    if payload.expiry_check_interval_minutes is not None:
        updates["expiry_check_interval_minutes"] = str(payload.expiry_check_interval_minutes)
    if payload.max_concurrent_jobs is not None:
        updates["max_concurrent_jobs"] = str(payload.max_concurrent_jobs)
    if payload.catalog_cache_ttl_seconds is not None:
        updates["catalog_cache_ttl_seconds"] = str(payload.catalog_cache_ttl_seconds)

    if payload.rclone_bwlimit is not None:
        try:
            updates["rclone_bwlimit"] = _validate_bwlimit(payload.rclone_bwlimit)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    if payload.clear_webhook_url:
        updates["webhook_url"] = ""
    elif payload.webhook_url is not None and payload.webhook_url.strip():
        updates["webhook_url"] = _validate_http_url(
            payload.webhook_url,
            "webhook_url",
            strip_trailing_slash=False,
        )

    if payload.clear_telegram_bot_token:
        updates["telegram_bot_token"] = ""
    elif payload.telegram_bot_token is not None and payload.telegram_bot_token.strip():
        updates["telegram_bot_token"] = payload.telegram_bot_token.strip()

    if payload.telegram_chat_id is not None:
        updates["telegram_chat_id"] = payload.telegram_chat_id.strip()

    if payload.admin_username is not None:
        new_user = payload.admin_username.strip()
        if not new_user:
            raise HTTPException(status_code=400, detail="admin_username cannot be empty")
        if new_user != settings.admin_username:
            updates["admin_username"] = new_user
            auth_changed = True

    if payload.new_password is not None and payload.new_password != "":
        if len(payload.new_password) < 4:
            raise HTTPException(status_code=400, detail="Password must be at least 4 characters")
        updates["admin_password_hash"] = hash_password(payload.new_password)
        updates["auth_disabled"] = "0"
        auth_changed = True

    if payload.auth_enabled is not None:
        if payload.auth_enabled:
            has_existing_pwd = bool(
                updates.get("admin_password_hash")
                or db.get_setting_raw("admin_password_hash")
                or settings._env_admin_password
            )
            if not has_existing_pwd:
                raise HTTPException(status_code=400, detail="Set a password before enabling login authentication")
            updates["auth_disabled"] = "0"
        else:
            updates["auth_disabled"] = "1"
        auth_changed = True

    if auth_changed:
        try:
            next_epoch = str(int(_session_epoch()) + 1)
        except ValueError:
            next_epoch = "1"
        updates["session_epoch"] = next_epoch

    await db.arun(db.set_settings, updates)

    if settings.rclone_remote != prev_remote:
        await rclone_client.invalidate_cache()
        await rotator.stream.restart_if_needed()
    if settings.jellyfin_url != prev_jf_url or jellyfin_client.get_api_key() != prev_jf_key:
        jellyfin_client.invalidate_cache()
    if settings.expiry_check_interval_minutes != prev_interval and scheduler.running:
        scheduler.add_job(
            rotator.run_expiry_cycle,
            trigger=IntervalTrigger(minutes=max(1, settings.expiry_check_interval_minutes), timezone=settings.timezone),
            id="expiry_check",
            replace_existing=True,
        )

    jf_status = await jellyfin_client.test_connection()
    if jf_status.get("authenticated"):
        await rotator.sync_leaving_soon()

    resp = JSONResponse({"ok": True, "jellyfin_status": jf_status, "auth_enabled": settings.auth_enabled})
    if auth_changed:
        secure_cookie = _should_use_secure_cookie(request)
        if settings.auth_enabled:
            token = _create_session_token(settings.admin_username, SESSION_TTL_SECONDS)
            resp.set_cookie(
                key=SESSION_COOKIE_NAME,
                value=token,
                httponly=True,
                samesite="lax",
                secure=secure_cookie,
                path="/",
            )
        else:
            resp.delete_cookie(
                key=SESSION_COOKIE_NAME,
                path="/",
                samesite="lax",
                httponly=True,
                secure=secure_cookie,
            )
    return resp


@app.get("/api/settings/bwlimit")
async def get_bwlimit() -> dict:
    return {"bwlimit": await db.arun(db.get_bwlimit, settings.rclone_bwlimit)}


@app.post("/api/settings/bwlimit")
async def update_bwlimit(payload: BwLimitUpdateRequest) -> dict:
    try:
        cleaned = _validate_bwlimit(payload.bwlimit)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    saved = await db.arun(db.set_bwlimit, cleaned)
    return {"bwlimit": saved}
