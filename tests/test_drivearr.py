from __future__ import annotations

import os
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings, hash_password, migrate_legacy_db_if_needed, verify_password
from app.db import Database
from app.poster_service import extract_tmdb_query, make_cache_key
from app.rclone_client import RcloneClient, find_local_artwork, inspect_local_folder


def test_tmdb_cache_key_namespacing() -> None:
    movie_key = make_cache_key("movie", "The Other Bennet Sister (2026)")
    tv_key = make_cache_key("tv", "The Other Bennet Sister (2026)")
    assert movie_key.startswith("movie_")
    assert tv_key.startswith("tv_")
    assert movie_key != tv_key


def test_extract_tmdb_query_strips_episode_and_season_tags() -> None:
    assert extract_tmdb_query("The.Other.Bennet.Sister.S01E01.1080p.WEB-DL.mkv") == (
        "The Other Bennet Sister",
        None,
    )
    assert extract_tmdb_query("Show.Name.2024.S01E02.720p") == ("Show Name", 2024)
    assert extract_tmdb_query("The Westies (2026) Season 1") == ("The Westies", 2026)


def test_multi_season_tv_hierarchy_artwork_and_summary(tmp_path: Path) -> None:
    show = tmp_path / "Show Name (2024)"
    s1 = show / "Season 01"
    s2 = show / "Season 02"
    s1.mkdir(parents=True)
    s2.mkdir(parents=True)
    (s1 / "S01E01.mkv").write_bytes(b"a" * 512)
    (s2 / "S02E01.mkv").write_bytes(b"b" * 1024)
    (s2 / "folder.jpg").write_bytes(b"seasonart")

    art = find_local_artwork(show)
    assert art is not None and art.name == "folder.jpg" and art.parent.name == "Season 02"

    summary = inspect_local_folder(show)
    assert summary["video_count"] == 2
    assert summary["artwork_count"] == 1
    assert summary["verified_local"] is True
    assert summary["total_bytes"] == 512 + 1024 + len(b"seasonart")

    (show / "poster.jpg").write_bytes(b"rootposter")
    root_art = find_local_artwork(show)
    assert root_art is not None and root_art.parent == show and root_art.name == "poster.jpg"


def test_password_hashing_and_legacy_db_path_migration(tmp_path: Path) -> None:
    encoded = hash_password("super-secret")
    assert verify_password("super-secret", encoded) is True
    assert verify_password("wrong-password", encoded) is False

    # Build a legacy rotator.db with old local_path prefix
    legacy_path = tmp_path / "rotator.db"
    conn = sqlite3.connect(str(legacy_path))
    conn.execute(
        """
        CREATE TABLE rotations (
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
    conn.execute(
        """
        INSERT INTO rotations (media_type, title, folder_name, remote_path, local_path, jellyfin_path, imported_at, status, updated_at)
        VALUES
            ('movie', 'The Shining', 'The Shining (1980)', 'remote_a:Media/Movies/The Shining (1980)',
             '/old/library/movies/The Shining (1980)', '/data/library/movies/The Shining (1980)',
             '2026-01-01T00:00:00Z', 'active', '2026-01-01T00:00:00Z'),
            ('tv', 'Andor', 'Andor', 'remote_a:Media/Shows/Andor',
             '/media/old/library/tv/Andor', '/data/library/tv/Andor',
             '2026-01-01T00:00:00Z', 'active', '2026-01-01T00:00:00Z');
        """
    )
    conn.commit()
    conn.close()

    target_db_path = tmp_path / "drivearr.db"
    migrated = migrate_legacy_db_if_needed(target_db_path)
    assert migrated == target_db_path
    assert (tmp_path / "rotator.db.pre-drivearr.bak").is_file()

    db = Database(target_db_path)
    try:
        remapped = db.migrate_library_paths_if_needed(Path("/media"))
        assert remapped == 2
        assert (tmp_path / "drivearr.db.pre-path-migration.bak").is_file()
        rows = {r["title"]: r["local_path"] for r in db.list_rotations()}
        assert rows == {
            "The Shining": "/media/movies/The Shining (1980)",
            "Andor": "/media/tv/Andor",
        }
        assert db.migrate_library_paths_if_needed(Path("/media")) == 0
    finally:
        db.close()


def test_runtime_settings_and_auth_endpoints(tmp_path: Path, monkeypatch) -> None:
    cfg_dir = tmp_path / "config"
    media_dir = tmp_path / "media"
    (media_dir / "movies").mkdir(parents=True)
    (media_dir / "tv").mkdir(parents=True)
    rclone_dir = cfg_dir / "rclone"
    rclone_dir.mkdir(parents=True)
    (rclone_dir / "rclone.conf").write_text("[demo]\ntype = local\n", encoding="utf-8")

    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("DB_PATH", str(cfg_dir / "drivearr.db"))
    monkeypatch.setenv("POSTER_CACHE_DIR", str(cfg_dir / "posters"))
    monkeypatch.setenv("RCLONE_CONFIG", str(rclone_dir / "rclone.conf"))
    monkeypatch.setenv("LOCAL_LIBRARY_ROOT", str(media_dir))
    monkeypatch.setenv("RCLONE_REMOTE", "")
    monkeypatch.setenv("ADMIN_PASSWORD", "")

    import app.main as main_mod

    # Rebind runtime settings cleanly to isolated tmp DB
    main_mod.settings.reload_env()
    test_db = Database(cfg_dir / "drivearr.db")
    main_mod.settings.bind_db(test_db)
    main_mod.db = test_db
    main_mod.jellyfin_client.db = test_db
    main_mod.rclone_client.db = test_db
    main_mod.poster_service.db = test_db
    main_mod.rotator.db = test_db

    try:
        with TestClient(main_mod.app) as client:
            res_health = client.get("/api/health")
            assert res_health.status_code == 200
            h = res_health.json()
            assert h["status"] == "ok"
            assert h["rclone_config_exists"] is True
            assert h["rclone_configured"] is False
            assert h["auth_enabled"] is False

            # Update settings via API and verify DB persistence & auth enforcement
            res_save = client.post(
                "/api/settings",
                json={
                    "rclone_remote": "demo:Media",
                    "jellyfin_url": "http://jellyfin:8096",
                    "jellyfin_library_root": "/media",
                    "leaving_soon_days": 21,
                    "min_free_disk_gib": 50,
                    "auth_enabled": True,
                    "admin_username": "manager",
                    "new_password": "password123",
                },
            )
            assert res_save.status_code == 200
            assert res_save.json()["auth_enabled"] is True

            # Verify settings masked/persisted
            res_get = client.get("/api/settings")
            assert res_get.status_code == 200
            s = res_get.json()
            assert s["rclone_remote"] == "demo:Media"
            assert s["leaving_soon_days"] == 21
            assert s["admin_username"] == "manager"
            assert s["auth_enabled"] is True

            # Clear cookie -> 401 on protected endpoint, then login with DB credentials
            client.cookies.clear()
            assert client.get("/api/settings").status_code == 401
            assert (
                client.post(
                    "/api/login",
                    json={"username": "manager", "password": "wrong"},
                ).status_code
                == 401
            )
            res_login = client.post(
                "/api/login",
                json={"username": "manager", "password": "password123"},
            )
            assert res_login.status_code == 200
            assert client.get("/api/settings").status_code == 200
    finally:
        main_mod.settings.bind_db(None)
        test_db.close()


def test_rclone_validate_remote_path_requires_config(tmp_path: Path, monkeypatch) -> None:
    s = Settings()
    monkeypatch.setenv("RCLONE_REMOTE", "")
    s.reload_env()
    import app.config as cfg_mod
    old_settings = cfg_mod.settings
    try:
        # Ensure empty remote fails cleanly in validate_remote_child_path
        import app.rclone_client as rc_mod
        monkeypatch.setattr(rc_mod, "settings", s)
        try:
            RcloneClient.validate_remote_child_path("demo:Media/Movies/Test")
            assert False, "Expected ValueError when rclone_remote is unset"
        except ValueError:
            pass
    finally:
        cfg_mod.settings = old_settings


def test_rclone_list_remote_dirs_and_subpath_persistence(tmp_path: Path, monkeypatch) -> None:
    cfg_dir = tmp_path / "config"
    media_dir = tmp_path / "media"
    (media_dir / "movies").mkdir(parents=True)
    (media_dir / "tv").mkdir(parents=True)
    rclone_dir = cfg_dir / "rclone"
    rclone_dir.mkdir(parents=True)
    (rclone_dir / "rclone.conf").write_text("[remote_a]\ntype = drive\n[remote_b]\ntype = s3\n", encoding="utf-8")

    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("DB_PATH", str(cfg_dir / "drivearr.db"))
    monkeypatch.setenv("POSTER_CACHE_DIR", str(cfg_dir / "posters"))
    monkeypatch.setenv("RCLONE_CONFIG", str(rclone_dir / "rclone.conf"))
    monkeypatch.setenv("LOCAL_LIBRARY_ROOT", str(media_dir))
    monkeypatch.setenv("RCLONE_REMOTE", "remote_a:Media")
    monkeypatch.setenv("ADMIN_PASSWORD", "")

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

    async def fake_run(cmd: str, *args: str, **kwargs) -> tuple[int, str, str]:
        if cmd == "listremotes":
            return 0, "remote_a:\nremote_b:\n", ""
        if cmd == "lsd":
            target = args[-1]
            if target == "remote_a:Media":
                return (
                    0,
                    "          -1 2026-06-23 02:24:46        -1 Movies\n"
                    "          -1 2026-06-23 03:48:59        -1 Shows\n"
                    "          -1 2026-06-23 02:24:51        -1 TV Extras\n",
                    "",
                )
            if target == "remote_b:SlowTimeout":
                raise TimeoutError()
            return (
                3,
                "",
                "2026/12/09 02:34:59 ERROR : error listing: directory not found\n"
                "2026/12/09 02:34:59 NOTICE: Failed to lsd with 2 errors: last error was: directory not found\n",
            )
        return 0, "", ""

    monkeypatch.setattr(main_mod.rclone_client, "_run", fake_run)

    try:
        with TestClient(main_mod.app) as client:
            # Verify dynamic /api/rclone/remotes parsing
            remotes_res = client.get("/api/rclone/remotes").json()
            assert remotes_res["remotes"] == ["remote_a:", "remote_b:"]

            # Verify initial subpath map seeded from saved rclone_remote
            s0 = client.get("/api/settings").json()
            assert s0["rclone_remote_subpaths"] == {"remote_a:": "Media"}

            # Persist multiple per-remote subpaths
            res_save = client.post(
                "/api/settings",
                json={
                    "rclone_remote": "remote_b:Archive/Media",
                    "rclone_remote_subpaths": {
                        "remote_a:": "Media",
                        "remote_b:": "Archive/Media",
                    },
                },
            )
            assert res_save.status_code == 200
            s1 = client.get("/api/settings").json()
            assert s1["rclone_remote"] == "remote_b:Archive/Media"
            assert s1["rclone_remote_subpaths"] == {
                "remote_a:": "Media",
                "remote_b:": "Archive/Media",
            }

            # Test /api/settings/test-rclone success
            res_ok = client.post("/api/settings/test-rclone", json={"rclone_remote": "remote_a:Media/"})
            assert res_ok.status_code == 200
            assert res_ok.json() == {
                "ok": True,
                "remote_root": "remote_a:Media",
                "folders": ["Movies", "Shows", "TV Extras"],
                "error": None,
            }

            # Test /api/settings/test-rclone missing directory
            res_err = client.post("/api/settings/test-rclone", json={"rclone_remote": "remote_b:Missing"})
            assert res_err.status_code == 200
            err_body = res_err.json()
            assert err_body["ok"] is False
            assert err_body["folders"] == []
            assert "directory not found" in err_body["error"]

            # Test /api/settings/test-rclone timeout handling
            res_timeout = client.post("/api/settings/test-rclone", json={"rclone_remote": "remote_b:SlowTimeout"})
            assert res_timeout.status_code == 200
            timeout_body = res_timeout.json()
            assert timeout_body["ok"] is False
            assert timeout_body["folders"] == []
            assert "Timed out" in timeout_body["error"]

            # Invalid syntax returns 400
            assert client.post("/api/settings/test-rclone", json={"rclone_remote": "no-colon"}).status_code == 400
            assert client.post("/api/settings/test-rclone", json={"rclone_remote": ":missingremote"}).status_code == 400
            assert client.post("/api/settings/test-rclone", json={"rclone_remote": "-v:foo"}).status_code == 400
    finally:
        main_mod.settings.bind_db(None)
        test_db.close()
