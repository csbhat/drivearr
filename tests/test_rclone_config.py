from __future__ import annotations

import stat
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.db import Database


def _bind_isolated_app(tmp_path: Path, monkeypatch, *, admin_password: str = ""):
    cfg_dir = tmp_path / "config"
    media_dir = tmp_path / "media"
    (media_dir / "movies").mkdir(parents=True)
    (media_dir / "tv").mkdir(parents=True)
    rclone_dir = cfg_dir / "rclone"
    rclone_dir.mkdir(parents=True)
    rclone_conf = rclone_dir / "rclone.conf"

    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("DB_PATH", str(cfg_dir / "drivearr.db"))
    monkeypatch.setenv("POSTER_CACHE_DIR", str(cfg_dir / "posters"))
    monkeypatch.setenv("RCLONE_CONFIG", str(rclone_conf))
    monkeypatch.setenv("LOCAL_LIBRARY_ROOT", str(media_dir))
    monkeypatch.setenv("RCLONE_REMOTE", "")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", admin_password)

    import app.main as main_mod
    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    main_mod.settings.reload_env()
    test_db = Database(cfg_dir / "drivearr.db")
    monkeypatch.setattr(main_mod, "scheduler", AsyncIOScheduler(timezone="UTC"))
    main_mod.settings.bind_db(test_db)
    main_mod.db = test_db
    main_mod.jellyfin_client.db = test_db
    main_mod.rclone_client.db = test_db
    main_mod.poster_service.db = test_db
    main_mod.rotator.db = test_db
    return main_mod, test_db, rclone_conf


def test_rclone_config_requires_auth_when_enabled(tmp_path: Path, monkeypatch) -> None:
    main_mod, test_db, _ = _bind_isolated_app(tmp_path, monkeypatch, admin_password="secret-password")
    try:
        with TestClient(main_mod.app) as client:
            assert client.get("/api/settings/rclone-config/status").status_code == 401
            assert client.post("/api/settings/rclone-config/upload", json={"content": "[a]\ntype = local\n"}).status_code == 401
            assert (
                client.post("/api/settings/rclone-config/oauth/authorize-cmd", json={"provider": "drive"}).status_code
                == 401
            )

            res_login = client.post("/api/login", json={"username": "admin", "password": "secret-password"})
            assert res_login.status_code == 200

            res_status = client.get("/api/settings/rclone-config/status")
            assert res_status.status_code == 200
            body = res_status.json()
            assert body["exists"] is False
            assert body["writable"] is True
            assert body["remotes"] == []
            assert {p["id"] for p in body["oauth_providers"]} == {"drive", "onedrive", "dropbox"}
    finally:
        main_mod.settings.bind_db(None)
        test_db.close()


def test_rclone_config_upload_json_backup_and_permissions(tmp_path: Path, monkeypatch) -> None:
    main_mod, test_db, rclone_conf = _bind_isolated_app(tmp_path, monkeypatch)
    first_ini = '[gdrive]\ntype = drive\ntoken = {"access_token":"abc%123"}\n'
    second_ini = "[gdrive]\ntype = drive\nscope = drive\n\n[onedrive]\ntype = onedrive\n"

    try:
        with TestClient(main_mod.app) as client:
            # First write into non-existent target (no backup created)
            res1 = client.post(
                "/api/settings/rclone-config/upload",
                json={"content": first_ini, "backup": True},
            )
            assert res1.status_code == 200, res1.text
            b1 = res1.json()
            assert b1["ok"] is True
            assert b1["backup_path"] is None
            assert b1["remotes"] == ["gdrive:"]
            assert rclone_conf.is_file()
            assert stat.S_IMODE(rclone_conf.stat().st_mode) == 0o600
            assert rclone_conf.read_text(encoding="utf-8") == first_ini

            # Status now reflects existence and detected remote
            status = client.get("/api/settings/rclone-config/status").json()
            assert status["exists"] is True
            assert status["writable"] is True
            assert status["path"] == str(rclone_conf)
            assert status["remotes"] == ["gdrive:"]

            # Second write with backup=True creates a 0600 backup with previous content
            res2 = client.post(
                "/api/settings/rclone-config/upload",
                json={"content": second_ini, "backup": True},
            )
            assert res2.status_code == 200, res2.text
            b2 = res2.json()
            assert b2["ok"] is True
            assert b2["backup_path"] is not None
            backup_path = Path(b2["backup_path"])
            assert backup_path.is_file()
            assert ".bak." in backup_path.name
            assert stat.S_IMODE(backup_path.stat().st_mode) == 0o600
            assert backup_path.read_text(encoding="utf-8") == first_ini
            assert stat.S_IMODE(rclone_conf.stat().st_mode) == 0o600
            assert b2["remotes"] == ["gdrive:", "onedrive:"]

            # Third write with backup=False skips backup creation
            before_backups = list(rclone_conf.parent.glob("rclone.conf.bak.*"))
            res3 = client.post(
                "/api/settings/rclone-config/upload",
                json={"content": "\ufeff[dropbox]\ntype = dropbox\n", "backup": False},
            )
            assert res3.status_code == 200, res3.text
            assert res3.json()["backup_path"] is None
            assert res3.json()["remotes"] == ["dropbox:"]
            assert len(list(rclone_conf.parent.glob("rclone.conf.bak.*"))) == len(before_backups)
    finally:
        main_mod.settings.bind_db(None)
        test_db.close()


def test_rclone_config_upload_multipart(tmp_path: Path, monkeypatch) -> None:
    main_mod, test_db, rclone_conf = _bind_isolated_app(tmp_path, monkeypatch)
    rclone_conf.write_text("[old]\ntype = local\n", encoding="utf-8")
    uploaded_ini = b"[media]\ntype = local\n"

    try:
        with TestClient(main_mod.app) as client:
            res = client.post(
                "/api/settings/rclone-config/upload",
                files={"file": ("rclone.conf", uploaded_ini, "text/plain")},
                data={"backup": "true"},
            )
            assert res.status_code == 200, res.text
            body = res.json()
            assert body["ok"] is True
            assert body["backup_path"] is not None
            assert Path(body["backup_path"]).read_text(encoding="utf-8") == "[old]\ntype = local\n"
            assert rclone_conf.read_text(encoding="utf-8") == "[media]\ntype = local\n"
            assert stat.S_IMODE(rclone_conf.stat().st_mode) == 0o600
            assert body["remotes"] == ["media:"]

            # Missing 'file' field returns 400
            res_missing = client.post(
                "/api/settings/rclone-config/upload",
                files={"other": ("x.conf", b"[a]\ntype = local\n", "text/plain")},
            )
            assert res_missing.status_code == 400
    finally:
        main_mod.settings.bind_db(None)
        test_db.close()


def test_rclone_config_upload_validation_errors(tmp_path: Path, monkeypatch) -> None:
    main_mod, test_db, rclone_conf = _bind_isolated_app(tmp_path, monkeypatch)
    original = "[existing]\ntype = local\n"
    rclone_conf.write_text(original, encoding="utf-8")

    try:
        with TestClient(main_mod.app) as client:
            # Empty content
            assert client.post("/api/settings/rclone-config/upload", json={"content": "   \n"}).status_code == 400
            # No section header
            assert client.post("/api/settings/rclone-config/upload", json={"content": "type = drive\n"}).status_code == 400
            # Broken INI syntax
            assert (
                client.post("/api/settings/rclone-config/upload", json={"content": "[unclosed\ntype = drive\n"}).status_code
                == 400
            )
            # Invalid UTF-8 via multipart
            assert (
                client.post(
                    "/api/settings/rclone-config/upload",
                    files={"file": ("rclone.conf", b"\xff\xfe[bad]", "application/octet-stream")},
                ).status_code
                == 400
            )
            # Exceeds 256 KB UTF-8 cap
            oversized = "[big]\ntype = local\ncomment = " + ("a" * (256 * 1024))
            assert client.post("/api/settings/rclone-config/upload", json={"content": oversized}).status_code == 413

            # rclone CLI failure leaves existing config untouched
            import app.rclone_config_router as router_mod

            async def failing_rclone(*args, **kwargs):
                if args[:2] == ("config", "file"):
                    return 1, "", "bad config syntax"
                return 0, "", ""

            monkeypatch.setattr(router_mod, "_run_rclone", failing_rclone)
            res_cli_fail = client.post(
                "/api/settings/rclone-config/upload",
                json={"content": "[valid_ini]\ntype = drive\n"},
            )
            assert res_cli_fail.status_code == 400
            assert "rclone validation failed" in res_cli_fail.json()["detail"]

            # Original file untouched throughout
            assert rclone_conf.read_text(encoding="utf-8") == original
    finally:
        main_mod.settings.bind_db(None)
        test_db.close()


@pytest.mark.parametrize("provider", ["drive", "onedrive", "dropbox", " Drive "])
def test_oauth_authorize_cmd_supported_providers(tmp_path: Path, monkeypatch, provider: str) -> None:
    main_mod, test_db, _ = _bind_isolated_app(tmp_path, monkeypatch)
    import app.rclone_config_router as router_mod

    async def forbid_exec(*args, **kwargs):
        raise AssertionError("oauth/authorize-cmd must never execute rclone")

    monkeypatch.setattr(router_mod, "_run_rclone", forbid_exec)

    try:
        with TestClient(main_mod.app) as client:
            res = client.post("/api/settings/rclone-config/oauth/authorize-cmd", json={"provider": provider})
            assert res.status_code == 200
            body = res.json()
            norm = provider.strip().lower()
            assert body["provider"] == norm
            assert body["command"] == f'rclone authorize "{norm}"'
            assert isinstance(body["instructions"], list) and len(body["instructions"]) >= 2
    finally:
        main_mod.settings.bind_db(None)
        test_db.close()


@pytest.mark.parametrize("bad_provider", ["", "s3", "drive; rm -rf /", "drive\" && id", "ftp"])
def test_oauth_authorize_cmd_rejects_unsupported(tmp_path: Path, monkeypatch, bad_provider: str) -> None:
    main_mod, test_db, _ = _bind_isolated_app(tmp_path, monkeypatch)
    try:
        with TestClient(main_mod.app) as client:
            res = client.post("/api/settings/rclone-config/oauth/authorize-cmd", json={"provider": bad_provider})
            assert res.status_code == 400
    finally:
        main_mod.settings.bind_db(None)
        test_db.close()
