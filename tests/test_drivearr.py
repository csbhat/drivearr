from __future__ import annotations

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

            # Clear cookie -> 401 on protected endpoint, public static logo remains 200 OK
            client.cookies.clear()
            assert client.get("/api/settings").status_code == 401
            res_logo_unauth = client.get("/static/logo.svg")
            assert res_logo_unauth.status_code == 200
            assert "image/svg+xml" in res_logo_unauth.headers.get("content-type", "")
            res_login_page = client.get("/login")
            assert res_login_page.status_code == 200
            assert "/static/logo.svg" in res_login_page.text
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

    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    import app.main as main_mod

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


def test_export_conflict_mode_link(tmp_path: Path, monkeypatch) -> None:
    cfg_dir = tmp_path / "config"
    media_dir = tmp_path / "media"
    movie_a = media_dir / "movies" / "Arrival (2016)"
    movie_b = media_dir / "movies" / "Dune (2021)"
    movie_a.mkdir(parents=True)
    movie_b.mkdir(parents=True)
    (media_dir / "tv").mkdir(parents=True)

    payload_a = b"video-bytes-arrival-12345"
    payload_b = b"video-bytes-dune-67890"
    (movie_a / "Arrival (2016).mkv").write_bytes(payload_a)
    (movie_b / "Dune (2021).mkv").write_bytes(payload_b)

    rclone_dir = cfg_dir / "rclone"
    rclone_dir.mkdir(parents=True)
    (rclone_dir / "rclone.conf").write_text("[remote_a]\ntype = drive\n", encoding="utf-8")

    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("DB_PATH", str(cfg_dir / "drivearr.db"))
    monkeypatch.setenv("POSTER_CACHE_DIR", str(cfg_dir / "posters"))
    monkeypatch.setenv("RCLONE_CONFIG", str(rclone_dir / "rclone.conf"))
    monkeypatch.setenv("LOCAL_LIBRARY_ROOT", str(media_dir))
    monkeypatch.setenv("RCLONE_REMOTE", "remote_a:Media")
    monkeypatch.setenv("ADMIN_PASSWORD", "")

    import json

    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    import app.main as main_mod

    main_mod.settings.reload_env()
    test_db = Database(cfg_dir / "drivearr.db")
    monkeypatch.setattr(main_mod, "scheduler", AsyncIOScheduler(timezone="UTC"))
    main_mod.settings.bind_db(test_db)
    main_mod.db = test_db
    main_mod.jellyfin_client.db = test_db
    main_mod.rclone_client.db = test_db
    main_mod.poster_service.db = test_db
    main_mod.rotator.db = test_db

    upload_calls: list[tuple[str, ...]] = []
    lsjson_targets: list[str] = []

    async def fake_export_folder(*args, **kwargs):
        upload_calls.append(tuple(str(a) for a in args))
        raise AssertionError("export_folder must not be invoked when conflict_mode='link'")

    async def fake_run(cmd: str, *args: str, **kwargs) -> tuple[int, str, str]:
        if cmd in {"copy", "sync", "move"}:
            upload_calls.append((cmd, *args))
            raise AssertionError(f"rclone {cmd} must not be invoked when conflict_mode='link'")
        if cmd == "lsjson":
            target = args[-1]
            lsjson_targets.append(target)
            if target == "remote_a:Media/Movies/Arrival (2016) [1080p]":
                return (
                    0,
                    json.dumps(
                        [
                            {
                                "Path": "Arrival (2016) [1080p].mkv",
                                "Name": "Arrival (2016) [1080p].mkv",
                                "Size": len(payload_a) + 100,  # size mismatch for delete_local check
                                "IsDir": False,
                            }
                        ]
                    ),
                    "",
                )
            if target == "remote_a:Media/Movies/Dune (2021) [4K]":
                return (
                    0,
                    json.dumps(
                        [
                            {
                                "Path": "Dune (2021).mkv",
                                "Name": "Dune (2021).mkv",
                                "Size": len(payload_b),
                                "IsDir": False,
                            }
                        ]
                    ),
                    "",
                )
            return 3, "", "directory not found"
        return 0, "", ""

    async def fake_jf_test(*args, **kwargs):
        return {"configured": False, "reachable": False, "authenticated": False}

    async def fake_jf_refresh(*args, **kwargs):
        return None

    async def fake_jf_sync(*args, **kwargs):
        return {"synced": False}

    monkeypatch.setattr(main_mod.rclone_client, "export_folder", fake_export_folder)
    monkeypatch.setattr(main_mod.rclone_client, "_run", fake_run)
    monkeypatch.setattr(main_mod.jellyfin_client, "test_connection", fake_jf_test)
    monkeypatch.setattr(main_mod.jellyfin_client, "refresh_library", fake_jf_refresh)
    monkeypatch.setattr(main_mod.rotator, "sync_leaving_soon", fake_jf_sync)

    try:
        with TestClient(main_mod.app) as client:
            # 1. keep_local links existing Drive folder without uploading
            res_keep = client.post(
                "/api/export",
                json={
                    "local_folder_name": "Arrival (2016)",
                    "media_type": "movie",
                    "post_action": "keep_local",
                    "conflict_mode": "link",
                    "target_drive_folder": "Arrival (2016) [1080p]",
                },
            )
            assert res_keep.status_code == 200
            exp_keep = res_keep.json()["item"]
            assert exp_keep["status"] == "completed"
            assert exp_keep["verified_remote"] == 1
            assert exp_keep["remote_path"] == "remote_a:Media/Movies/Arrival (2016) [1080p]"
            assert movie_a.is_dir()
            assert upload_calls == []
            assert "remote_a:Media/Movies/Arrival (2016) [1080p]" in lsjson_targets
            meta = test_db.get_media_metadata(make_cache_key("movie", "Arrival (2016) [1080p]"))
            assert meta is not None and meta["remote_path"] == "remote_a:Media/Movies/Arrival (2016) [1080p]"

            # 2. keep_rotation records active rotation pointing to linked Drive folder
            res_rot = client.post(
                "/api/export",
                json={
                    "local_folder_name": "Arrival (2016)",
                    "media_type": "movie",
                    "post_action": "keep_rotation",
                    "ttl_days": 30,
                    "conflict_mode": "link",
                    "target_drive_folder": "Arrival (2016) [1080p]",
                },
            )
            assert res_rot.status_code == 200
            rot_row = test_db.get_active_by_local_path(str(movie_a))
            assert rot_row is not None
            assert rot_row["remote_path"] == "remote_a:Media/Movies/Arrival (2016) [1080p]"
            assert rot_row["expires_at"] is not None
            assert upload_calls == []

            # 3. delete_local returns 409 remote_video_mismatch when Drive lsjson file/size verification fails
            res_refuse = client.post(
                "/api/export",
                json={
                    "local_folder_name": "Arrival (2016)",
                    "media_type": "movie",
                    "post_action": "delete_local",
                    "conflict_mode": "link",
                    "target_drive_folder": "Arrival (2016) [1080p]",
                },
            )
            assert res_refuse.status_code == 409
            refuse_body = res_refuse.json()
            assert refuse_body["code"] == "remote_video_mismatch"
            assert "verification failed" in refuse_body["detail"].lower()
            assert (movie_a / "Arrival (2016).mkv").is_file()
            assert upload_calls == []

            # 4. delete_local succeeds when Drive lsjson verification passes (no upload invoked)
            res_del = client.post(
                "/api/export",
                json={
                    "local_folder_name": "Dune (2021)",
                    "media_type": "movie",
                    "post_action": "delete_local",
                    "conflict_mode": "link",
                    "target_drive_folder": "Dune (2021) [4K]",
                },
            )
            assert res_del.status_code == 200
            exp_del = res_del.json()["item"]
            assert exp_del["status"] == "completed"
            assert exp_del["verified_remote"] == 1
            assert exp_del["remote_path"] == "remote_a:Media/Movies/Dune (2021) [4K]"
            assert not movie_b.exists()
            assert upload_calls == []
    finally:
        main_mod.settings.bind_db(None)
        test_db.close()


def test_import_disk_check_accounts_for_queued_and_inflight_bytes(tmp_path: Path, monkeypatch) -> None:
    import asyncio
    import json

    from app.jellyfin_client import JellyfinClient
    from app.poster_service import PosterService
    from app.rotator_service import RotatorService

    cfg_dir = tmp_path / "config"
    media_dir = tmp_path / "media"
    (media_dir / "movies").mkdir(parents=True)
    (media_dir / "tv").mkdir(parents=True)
    cfg_dir.mkdir(parents=True)

    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("DB_PATH", str(cfg_dir / "drivearr.db"))
    monkeypatch.setenv("POSTER_CACHE_DIR", str(cfg_dir / "posters"))
    monkeypatch.setenv("LOCAL_LIBRARY_ROOT", str(media_dir))
    monkeypatch.setenv("RCLONE_REMOTE", "remote_a:Media")
    monkeypatch.setenv("MIN_FREE_DISK_GIB", "50")

    import app.rclone_client as rc_mod
    import app.rotator_service as svc_mod
    svc_mod.settings.reload_env()
    monkeypatch.setattr(rc_mod, "settings", svc_mod.settings)

    test_db = Database(cfg_dir / "drivearr.db")
    svc_mod.settings.bind_db(test_db)
    rclone = RcloneClient(test_db)
    jf = JellyfinClient(test_db)
    posters = PosterService(test_db, rclone, jf, cache_dir=cfg_dir / "posters")
    rotator = RotatorService(test_db, rclone, jf, posters)

    gib = 1024 ** 3
    # 120 GiB free on disk; 50 GiB min reserve -> 70 GiB usable before reservations
    monkeypatch.setattr(rotator, "_get_free_disk_bytes", lambda: 120 * gib)

    # Seed one queued (50 GiB remaining) and one importing (40 GiB total, 30 GiB done -> 10 GiB remaining)
    # Total uncommitted = 60 GiB -> 120 - 60 = 60 GiB available (10 GiB above 50 GiB reserve)
    test_db.create_rotation(
        media_type="movie",
        title="Queued Film",
        folder_name="Queued Film (2024)",
        remote_path="remote_a:Media/Movies/Queued Film (2024)",
        local_path=str(media_dir / "movies" / "Queued Film (2024)"),
        jellyfin_path="/media/movies/Queued Film (2024)",
        expires_at=None,
        pinned=True,
        status="queued",
        size_bytes=50 * gib,
    )
    test_db.create_rotation(
        media_type="movie",
        title="Importing Film",
        folder_name="Importing Film (2024)",
        remote_path="remote_a:Media/Movies/Importing Film (2024)",
        local_path=str(media_dir / "movies" / "Importing Film (2024)"),
        jellyfin_path="/media/movies/Importing Film (2024)",
        expires_at=None,
        pinned=True,
        status="importing",
        size_bytes=40 * gib,
        progress_json=json.dumps({"bytes_transferred": 30 * gib, "total_bytes": 40 * gib}),
    )
    failed_row = test_db.create_rotation(
        media_type="movie",
        title="Retryable Film",
        folder_name="Retryable Film (2024)",
        remote_path="remote_a:Media/Movies/Retryable Film (2024)",
        local_path=str(media_dir / "movies" / "Retryable Film (2024)"),
        jellyfin_path="/media/movies/Retryable Film (2024)",
        expires_at=None,
        pinned=True,
        status="failed",
        size_bytes=12 * gib,
    )

    async def fake_list_remote_files(remote_path: str, **kwargs):
        if "TooBig" in remote_path:
            return [{"Name": "movie.mkv", "Size": 15 * gib}]
        if "Retryable" in remote_path:
            return [{"Name": "movie.mkv", "Size": 8 * gib}]
        return [{"Name": "movie.mkv", "Size": 5 * gib}]

    async def noop_import(*args, **kwargs):
        return None

    monkeypatch.setattr(rclone, "list_remote_files", fake_list_remote_files)
    monkeypatch.setattr(rotator, "_run_import_task", noop_import)

    try:
        assert rotator._reserved_import_bytes() == 60 * gib

        # 15 GiB > 10 GiB headroom -> blocked
        try:
            asyncio.run(
                rotator.start_import(
                    remote_path="remote_a:Media/Movies/TooBig (2024)",
                    media_type="movie",
                )
            )
            assert False, "Expected ValueError due to reserved queued/importing bytes"
        except ValueError as exc:
            assert "reserved by queued/importing jobs" in str(exc)

        # Retryable 8 GiB <= 10 GiB headroom -> succeeds and excludes itself
        retried = asyncio.run(rotator.retry_job(f"rotation:{failed_row['id']}"))
        assert retried["item"]["status"] == "queued"

        # Now reserved is 60 + 8 = 68 GiB (2 GiB headroom); 5 GiB fails
        try:
            asyncio.run(
                rotator.start_import(
                    remote_path="remote_a:Media/Movies/FitsBefore (2024)",
                    media_type="movie",
                )
            )
            assert False, "Expected ValueError after retried job reserved 8 GiB"
        except ValueError as exc:
            assert "Insufficient disk space" in str(exc)
    finally:
        svc_mod.settings.bind_db(None)
        test_db.close()


def test_artwork_rel_sanitization_and_https_cookies_and_health(tmp_path: Path, monkeypatch) -> None:
    import asyncio
    cfg_dir = tmp_path / "config"
    media_dir = tmp_path / "media"
    (media_dir / "movies").mkdir(parents=True)
    (media_dir / "tv").mkdir(parents=True)
    rclone_dir = cfg_dir / "rclone"
    rclone_dir.mkdir(parents=True)
    (rclone_dir / "rclone.conf").write_text("[remote_a]\ntype = drive\n", encoding="utf-8")

    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("DB_PATH", str(cfg_dir / "drivearr.db"))
    monkeypatch.setenv("POSTER_CACHE_DIR", str(cfg_dir / "posters"))
    monkeypatch.setenv("RCLONE_CONFIG", str(rclone_dir / "rclone.conf"))
    monkeypatch.setenv("LOCAL_LIBRARY_ROOT", str(media_dir))
    monkeypatch.setenv("RCLONE_REMOTE", "remote_a:Media")
    monkeypatch.setenv("JELLYFIN_URL", "http://jellyfin:8096")
    monkeypatch.setenv("JELLYFIN_API_KEY", "jf-secret-key")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "secretpass")
    monkeypatch.setenv("SESSION_COOKIE_SECURE", "auto")

    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    import app.main as main_mod
    from app.poster_service import validate_artwork_rel

    main_mod.settings.reload_env()
    test_db = Database(cfg_dir / "drivearr.db")
    monkeypatch.setattr(main_mod, "scheduler", AsyncIOScheduler(timezone="UTC"))
    main_mod.settings.bind_db(test_db)
    main_mod.db = test_db
    main_mod.jellyfin_client.db = test_db
    main_mod.rclone_client.db = test_db
    main_mod.poster_service.db = test_db
    main_mod.rotator.db = test_db

    # Validate helper directly
    assert validate_artwork_rel("Season 01/folder.jpg") == "Season 01/folder.jpg"
    for bad_rel in ("../../etc/passwd", "/abs/poster.jpg", "sub\\poster.jpg", "..", "a//b.jpg"):
        try:
            validate_artwork_rel(bad_rel)
            assert False, f"Expected ValueError for {bad_rel!r}"
        except ValueError:
            pass

    jf_calls = 0

    async def fake_jf_test(*args, **kwargs):
        nonlocal jf_calls
        jf_calls += 1
        return {
            "url": "http://jellyfin:8096",
            "configured": True,
            "reachable": True,
            "authenticated": True,
            "server_name": "MockJF",
            "version": "10.10.0",
            "error": None,
        }

    async def fake_copy_single(*args, **kwargs):
        raise AssertionError("copy_single_file must not be called with invalid artwork_rel")

    monkeypatch.setattr(main_mod.jellyfin_client, "test_connection", fake_jf_test)
    monkeypatch.setattr(main_mod.rclone_client, "copy_single_file", fake_copy_single)

    try:
        # ensure_cached rejects bad artwork_rel directly
        try:
            asyncio.run(
                main_mod.poster_service.ensure_cached(
                    media_type="movie",
                    folder_name="Arrival (2016)",
                    remote_path="remote_a:Media/Movies/Arrival (2016)",
                    artwork_rel="../secret.jpg",
                )
            )
            assert False, "Expected ValueError from ensure_cached"
        except ValueError:
            pass

        with TestClient(main_mod.app) as client:
            # 1. /api/health default is fast/local-only (no Jellyfin network call)
            res_fast = client.get("/api/health")
            assert res_fast.status_code == 200
            assert jf_calls == 0
            assert res_fast.json()["jellyfin"]["configured"] is True
            assert res_fast.json()["jellyfin"]["reachable"] is None

            # 2. /api/health?deep=true calls Jellyfin
            res_deep = client.get("/api/health?deep=true")
            assert res_deep.status_code == 200
            assert jf_calls == 1
            assert res_deep.json()["jellyfin"]["authenticated"] is True
            assert res_deep.json()["jellyfin"]["server_name"] == "MockJF"

            # 3. Cookie Secure attribute respects SESSION_COOKIE_SECURE & X-Forwarded-Proto
            res_http = client.post(
                "/api/login",
                json={"username": "admin", "password": "secretpass"},
            )
            assert res_http.status_code == 200
            set_cookie_http = res_http.headers.get("set-cookie", "")
            assert "drivearr_session=" in set_cookie_http
            assert "Secure" not in set_cookie_http

            res_https = client.post(
                "/api/login",
                json={"username": "admin", "password": "secretpass"},
                headers={"X-Forwarded-Proto": "https"},
            )
            assert res_https.status_code == 200
            set_cookie_https = res_https.headers.get("set-cookie", "")
            assert "Secure" in set_cookie_https

            monkeypatch.setenv("SESSION_COOKIE_SECURE", "true")
            main_mod.settings.reload_env()
            res_forced = client.post(
                "/api/login",
                json={"username": "admin", "password": "secretpass"},
            )
            assert res_forced.status_code == 200
            assert "Secure" in res_forced.headers.get("set-cookie", "")

            monkeypatch.setenv("SESSION_COOKIE_SECURE", "false")
            main_mod.settings.reload_env()
            res_disabled = client.post(
                "/api/login",
                json={"username": "admin", "password": "secretpass"},
                headers={"X-Forwarded-Proto": "https"},
            )
            assert res_disabled.status_code == 200
            assert "Secure" not in res_disabled.headers.get("set-cookie", "")

            # 4. /api/posters rejects invalid artwork_rel with HTTP 400
            key = make_cache_key("movie", "Arrival (2016)")
            for bad in ("../../etc/passwd", "/poster.jpg", "a\\b.jpg"):
                r_bad = client.get(f"/api/posters/{key}", params={"artwork_rel": bad})
                assert r_bad.status_code == 400
    finally:
        main_mod.settings.bind_db(None)
        test_db.close()


def test_sqlite_busy_timeout_and_deferred_activity_pruning(tmp_path: Path) -> None:
    db = Database(tmp_path / "drivearr.db")
    try:
        timeout_val = db._conn.execute("PRAGMA busy_timeout;").fetchone()[0]
        assert timeout_val == 5000

        for idx in range(512):
            db.log_activity(level="info", event_type="import", title=f"Event {idx}", details="ok")

        # Pruning should NOT happen automatically on insert
        count_before = db._conn.execute("SELECT COUNT(*) FROM activity_log").fetchone()[0]
        assert count_before == 512

        pruned = db.prune_activity_log(max_rows=500)
        assert pruned == 12
        count_after = db._conn.execute("SELECT COUNT(*) FROM activity_log").fetchone()[0]
        assert count_after == 500
    finally:
        db.close()


def test_export_parity_ignores_transient_jellyfin_sidecars(tmp_path: Path, monkeypatch) -> None:
    import asyncio
    import json

    from app.rclone_client import EXPORT_EXCLUDES, is_ignored_export_relpath

    movie_dir = tmp_path / "Movie (2024)"
    trickplay_dir = movie_dir / "Movie (2024).trickplay" / "320 - 10x10"
    extrafanart_dir = movie_dir / "extrafanart"
    trickplay_dir.mkdir(parents=True)
    extrafanart_dir.mkdir(parents=True)

    video_bytes = b"main-movie-payload"
    (movie_dir / "Movie (2024).mkv").write_bytes(video_bytes)
    (movie_dir / "Movie (2024).nfo").write_text("<movie/>", encoding="utf-8")
    (trickplay_dir / "0.jpg").write_bytes(b"tiles")
    (extrafanart_dir / "fanart1.jpg").write_bytes(b"fanart")
    (movie_dir / "scan.tmp").write_bytes(b"tmp")
    (movie_dir / "upload.part").write_bytes(b"part")
    (movie_dir / ".DS_Store").write_bytes(b"junk")

    assert is_ignored_export_relpath("Movie (2024).nfo") is True
    assert is_ignored_export_relpath("Movie (2024).trickplay/320 - 10x10/0.jpg") is True
    assert is_ignored_export_relpath("extrafanart/fanart1.jpg") is True
    assert is_ignored_export_relpath("scan.tmp") is True
    assert is_ignored_export_relpath("upload.part") is True
    assert is_ignored_export_relpath("Movie (2024).mkv") is False

    cmd = RcloneClient._build_copy_cmd("/src", "remote:dst", extra_excludes=EXPORT_EXCLUDES)
    assert "*.nfo" in cmd
    assert "*.trickplay/**" in cmd
    assert "extrafanart/**" in cmd
    assert "*.tmp" in cmd
    assert "*.part" in cmd

    rclone = RcloneClient()

    async def fake_run(cmd_name: str, *args: str, **kwargs):
        assert cmd_name == "lsjson"
        return (
            0,
            json.dumps(
                [
                    {
                        "Path": "Movie (2024).mkv",
                        "Name": "Movie (2024).mkv",
                        "Size": len(video_bytes),
                        "IsDir": False,
                    }
                ]
            ),
            "",
        )

    monkeypatch.setattr(rclone, "_run", fake_run)
    ok, msg = asyncio.run(rclone.verify_all_local_files_on_remote(movie_dir, "remote_a:Media/Movies/Movie (2024)"))
    assert ok is True, msg

    # Ensure real media size mismatch still fails
    (movie_dir / "Movie (2024).mkv").write_bytes(video_bytes + b"-extra")
    ok_bad, msg_bad = asyncio.run(rclone.verify_all_local_files_on_remote(movie_dir, "remote_a:Media/Movies/Movie (2024)"))
    assert ok_bad is False
    assert "Movie (2024).mkv" in msg_bad


def _setup_isolated_rotator(tmp_path: Path, monkeypatch):
    import app.jellyfin_client as jf_mod
    import app.poster_service as ps_mod
    import app.rclone_client as rc_mod
    import app.rotator_service as svc_mod
    from app.jellyfin_client import JellyfinClient
    from app.poster_service import PosterService
    from app.rotator_service import RotatorService

    cfg_dir = tmp_path / "config"
    media_dir = tmp_path / "media"
    (media_dir / "movies").mkdir(parents=True)
    (media_dir / "tv").mkdir(parents=True)
    cfg_dir.mkdir(parents=True)

    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("DB_PATH", str(cfg_dir / "drivearr.db"))
    monkeypatch.setenv("POSTER_CACHE_DIR", str(cfg_dir / "posters"))
    monkeypatch.setenv("LOCAL_LIBRARY_ROOT", str(media_dir))
    monkeypatch.setenv("RCLONE_REMOTE", "remote_a:Media")

    svc_mod.settings.reload_env()
    monkeypatch.setattr(rc_mod, "settings", svc_mod.settings)
    monkeypatch.setattr(ps_mod, "settings", svc_mod.settings)
    monkeypatch.setattr(jf_mod, "settings", svc_mod.settings)

    test_db = Database(cfg_dir / "drivearr.db")
    svc_mod.settings.bind_db(test_db)
    rclone = RcloneClient(test_db)
    jf = JellyfinClient(test_db)
    posters = PosterService(test_db, rclone, jf, cache_dir=cfg_dir / "posters")
    rotator = RotatorService(test_db, rclone, jf, posters)
    return test_db, rclone, jf, posters, rotator, media_dir, svc_mod


def test_run_expiry_cycle_watched_24h_dedup_and_parity_guards(tmp_path: Path, monkeypatch) -> None:
    import asyncio
    from datetime import datetime, timedelta, timezone

    monkeypatch.setenv("WATCHED_AUTO_SHORTEN_DAYS", "3")
    monkeypatch.setenv("AUTO_EVICT_ON_LOW_DISK", "false")
    test_db, rclone, jf, _, rotator, media_dir, svc_mod = _setup_isolated_rotator(tmp_path, monkeypatch)

    try:
        now = datetime.now(timezone.utc)

        watched_dir = media_dir / "movies" / "Watched Film (2024)"
        warn_dir = media_dir / "movies" / "Expiring Soon (2024)"
        expired_ok_dir = media_dir / "movies" / "Expired Verified (2024)"
        expired_bad_dir = media_dir / "movies" / "Expired Unverified (2024)"
        for d in (watched_dir, warn_dir, expired_ok_dir, expired_bad_dir):
            d.mkdir(parents=True)
            (d / f"{d.name}.mkv").write_bytes(b"video-bytes")

        watched_row = test_db.create_rotation(
            media_type="movie",
            title="Watched Film",
            folder_name="Watched Film (2024)",
            remote_path="remote_a:Media/Movies/Watched Film (2024)",
            local_path=str(watched_dir),
            jellyfin_path="/media/movies/Watched Film (2024)",
            expires_at=(now + timedelta(days=20)).isoformat(),
            pinned=False,
            status="active",
            size_bytes=1024,
        )
        warn_row = test_db.create_rotation(
            media_type="movie",
            title="Expiring Soon",
            folder_name="Expiring Soon (2024)",
            remote_path="remote_a:Media/Movies/Expiring Soon (2024)",
            local_path=str(warn_dir),
            jellyfin_path="/media/movies/Expiring Soon (2024)",
            expires_at=(now + timedelta(hours=12)).isoformat(),
            pinned=False,
            status="active",
            size_bytes=1024,
        )
        ok_row = test_db.create_rotation(
            media_type="movie",
            title="Expired Verified",
            folder_name="Expired Verified (2024)",
            remote_path="remote_a:Media/Movies/Expired Verified (2024)",
            local_path=str(expired_ok_dir),
            jellyfin_path="/media/movies/Expired Verified (2024)",
            expires_at=(now - timedelta(hours=1)).isoformat(),
            pinned=False,
            status="active",
            size_bytes=1024,
        )
        bad_row = test_db.create_rotation(
            media_type="movie",
            title="Expired Unverified",
            folder_name="Expired Unverified (2024)",
            remote_path="remote_a:Media/Movies/Expired Unverified (2024)",
            local_path=str(expired_bad_dir),
            jellyfin_path="/media/movies/Expired Unverified (2024)",
            expires_at=(now - timedelta(hours=1)).isoformat(),
            pinned=False,
            status="active",
            size_bytes=1024,
        )

        async def fake_jf_index(force_refresh: bool = False):
            return [
                {
                    "Id": "jf-1",
                    "Name": "Watched Film",
                    "Type": "Movie",
                    "Path": "/media/movies/Watched Film (2024)/Watched Film (2024).mkv",
                    "UserData": {"Played": True},
                }
            ]

        async def fake_verify(local_path: Path, remote_path: str):
            if "Expired Unverified" in str(local_path):
                return False, "Missing on remote"
            return True, "Verified"

        async def fake_sync():
            return {"synced": True, "added": 0, "removed": 0, "members": 0}

        async def fake_refresh():
            return True

        notifications: list[tuple[str, str]] = []
        monkeypatch.setattr(rotator, "_notify", lambda title, msg, priority="default": notifications.append((title, msg)))
        monkeypatch.setattr(jf, "get_library_index", fake_jf_index)
        monkeypatch.setattr(jf, "refresh_library", fake_refresh)
        monkeypatch.setattr(rclone, "verify_local_backed_up_on_remote", fake_verify)
        monkeypatch.setattr(rotator, "sync_leaving_soon", fake_sync)

        # First cycle: shortens watched item, warns <24h once, deletes verified expired, preserves unverified expired
        res1 = asyncio.run(rotator.run_expiry_cycle())
        assert watched_row["id"] in res1["watched_shortened"]
        assert warn_row["id"] in res1["warned_24h"]
        assert ok_row["id"] in res1["removed"]
        assert bad_row["id"] not in res1["removed"]
        assert any(e["id"] == bad_row["id"] for e in res1["errors"])

        # Verify watched TTL shortened to ~3 days
        watched_after = test_db.get_rotation(watched_row["id"])
        assert watched_after is not None and watched_after["expires_at"] is not None
        watched_exp = datetime.fromisoformat(watched_after["expires_at"])
        assert watched_exp <= now + timedelta(days=3, minutes=5)

        # Verify disk state
        assert not expired_ok_dir.exists()
        assert test_db.get_rotation(ok_row["id"])["status"] == "removed"
        assert expired_bad_dir.is_dir()
        bad_after = test_db.get_rotation(bad_row["id"])
        assert bad_after["status"] == "active"
        assert "Missing on remote" in (bad_after["last_error"] or "")

        # Verify 24h warning deduplicated on second cycle
        warn_titles_1 = [t for t, _ in notifications if "Expiring Soon (<24h)" in t]
        assert len(warn_titles_1) == 1
        assert test_db.get_rotation(warn_row["id"])["notified_24h"] == 1

        notifications.clear()
        res2 = asyncio.run(rotator.run_expiry_cycle())
        assert res2["warned_24h"] == []
        warn_titles_2 = [t for t, _ in notifications if "Expiring Soon (<24h)" in t]
        assert warn_titles_2 == []
    finally:
        svc_mod.settings.bind_db(None)
        test_db.close()


def test_evict_for_low_disk_respects_pin_order_and_threshold(tmp_path: Path, monkeypatch) -> None:
    import asyncio
    from datetime import datetime, timedelta, timezone

    monkeypatch.setenv("AUTO_EVICT_ON_LOW_DISK", "true")
    monkeypatch.setenv("MIN_FREE_DISK_GIB", "100")
    test_db, rclone, jf, _, rotator, media_dir, svc_mod = _setup_isolated_rotator(tmp_path, monkeypatch)

    try:
        gib = 1024 ** 3
        now = datetime.now(timezone.utc)
        pinned_old_dir = media_dir / "movies" / "Pinned Old (2020)"
        oldest_dir = media_dir / "movies" / "Oldest Unpinned (2021)"
        middle_dir = media_dir / "movies" / "Middle Unpinned (2022)"
        newest_dir = media_dir / "movies" / "Newest Unpinned (2023)"
        for d in (pinned_old_dir, oldest_dir, middle_dir, newest_dir):
            d.mkdir(parents=True)
            (d / "movie.mkv").write_bytes(b"video")

        def insert_rot(folder: Path, imported_offset_days: int, *, pinned: bool = False):
            row = test_db.create_rotation(
                media_type="movie",
                title=folder.name,
                folder_name=folder.name,
                remote_path=f"remote_a:Media/Movies/{folder.name}",
                local_path=str(folder),
                jellyfin_path=f"/media/movies/{folder.name}",
                expires_at=(now + timedelta(days=30)).isoformat(),
                pinned=pinned,
                status="active",
                size_bytes=30 * gib,
            )
            test_db.update_rotation(
                row["id"],
                imported_at=(now - timedelta(days=imported_offset_days)).isoformat(),
            )
            return row

        pinned_row = insert_rot(pinned_old_dir, 30, pinned=True)
        oldest_row = insert_rot(oldest_dir, 20)
        middle_row = insert_rot(middle_dir, 10)
        newest_row = insert_rot(newest_dir, 5)

        free_state = {"bytes": 75 * gib}

        async def fake_verify(local_path: Path, remote_path: str):
            return True, "Verified"

        async def fake_sync():
            return {"synced": True}

        async def fake_refresh():
            return True

        orig_rmtree = __import__("shutil").rmtree

        def fake_rmtree(path, *args, **kwargs):
            orig_rmtree(path, *args, **kwargs)
            free_state["bytes"] += 30 * gib

        monkeypatch.setattr(rotator, "_get_free_disk_bytes", lambda: free_state["bytes"])
        monkeypatch.setattr(rclone, "verify_local_backed_up_on_remote", fake_verify)
        monkeypatch.setattr(rotator, "sync_leaving_soon", fake_sync)
        monkeypatch.setattr(jf, "refresh_library", fake_refresh)
        monkeypatch.setattr("app.rotator_service.shutil.rmtree", fake_rmtree)

        # 75 GiB -> evicts oldest (105 GiB >= 100 GiB) -> stops before middle & newest; skips pinned
        evicted, errors = asyncio.run(rotator.evict_for_low_disk())
        assert errors == []
        assert evicted == [oldest_row["id"]]
        assert pinned_old_dir.is_dir()
        assert not oldest_dir.exists()
        assert middle_dir.is_dir()
        assert newest_dir.is_dir()
        assert test_db.get_rotation(pinned_row["id"])["status"] == "active"
        assert test_db.get_rotation(middle_row["id"])["status"] == "active"
        assert test_db.get_rotation(newest_row["id"])["status"] == "active"
    finally:
        svc_mod.settings.bind_db(None)
        test_db.close()


def test_remove_rotation_blocks_shutil_rmtree_when_verification_fails(tmp_path: Path, monkeypatch) -> None:
    import asyncio
    from datetime import datetime, timedelta, timezone

    test_db, rclone, _, _, rotator, media_dir, svc_mod = _setup_isolated_rotator(tmp_path, monkeypatch)

    try:
        movie_dir = media_dir / "movies" / "Protected Film (2024)"
        movie_dir.mkdir(parents=True)
        video_file = movie_dir / "Protected Film (2024).mkv"
        video_file.write_bytes(b"important-local-data")

        row = test_db.create_rotation(
            media_type="movie",
            title="Protected Film",
            folder_name="Protected Film (2024)",
            remote_path="remote_a:Media/Movies/Protected Film (2024)",
            local_path=str(movie_dir),
            jellyfin_path="/media/movies/Protected Film (2024)",
            expires_at=(datetime.now(timezone.utc) + timedelta(days=5)).isoformat(),
            pinned=False,
            status="active",
            size_bytes=20,
        )

        async def fail_verify(local_path: Path, remote_path: str):
            return False, "Size mismatch on Protected Film (2024).mkv"

        def forbid_rmtree(*args, **kwargs):
            raise AssertionError("shutil.rmtree must NEVER be called when remote verification fails")

        monkeypatch.setattr(rclone, "verify_local_backed_up_on_remote", fail_verify)
        monkeypatch.setattr("app.rotator_service.shutil.rmtree", forbid_rmtree)

        try:
            asyncio.run(rotator.remove_rotation(row["id"]))
            assert False, "Expected RuntimeError when safety verification fails"
        except RuntimeError as exc:
            assert "Safety check blocked deletion" in str(exc)

        assert video_file.is_file()
        after = test_db.get_rotation(row["id"])
        assert after["status"] == "active"
        assert "Safety check blocked deletion" in (after["last_error"] or "")
        acts = test_db.list_activity(limit=5, event_type="removal")
        assert acts and acts[0]["level"] == "error"
    finally:
        svc_mod.settings.bind_db(None)
        test_db.close()


def test_cancel_job_and_retry_job_lifecycle(tmp_path: Path, monkeypatch) -> None:
    import asyncio
    from datetime import datetime, timedelta, timezone

    test_db, rclone, _, _, rotator, media_dir, svc_mod = _setup_isolated_rotator(tmp_path, monkeypatch)

    try:
        partial_dir = media_dir / "movies" / "Cancelled Movie (2024)"
        partial_dir.mkdir(parents=True)
        (partial_dir / "movie.mkv.partial").write_bytes(b"partial")

        row = test_db.create_rotation(
            media_type="movie",
            title="Cancelled Movie",
            folder_name="Cancelled Movie (2024)",
            remote_path="remote_a:Media/Movies/Cancelled Movie (2024)",
            local_path=str(partial_dir),
            jellyfin_path="/media/movies/Cancelled Movie (2024)",
            expires_at=(datetime.now(timezone.utc) + timedelta(days=30)).isoformat(),
            pinned=False,
            status="importing",
            size_bytes=1024,
            progress_text="45%",
            progress_json='{"percent": 45}',
        )

        terminated_keys: list[str] = []
        spawned_coros: list[str] = []

        async def fake_terminate(job_id: str) -> bool:
            terminated_keys.append(job_id)
            return False

        async def fake_list_remote_files(remote_path: str, **kwargs):
            return [{"Name": "Cancelled Movie (2024).mkv", "Size": 2048}]

        async def fake_run_import(*args, **kwargs):
            spawned_coros.append("import_started")

        monkeypatch.setattr(rclone, "terminate_job_process", fake_terminate)
        monkeypatch.setattr(rclone, "list_remote_files", fake_list_remote_files)
        monkeypatch.setattr(rotator, "_run_import_task", fake_run_import)

        async def run_scenario():
            # Cancel active/importing job
            cancel_res = await rotator.cancel_job(f"rotation:{row['id']}")
            assert cancel_res["item"]["status"] == "cancelled"
            assert cancel_res["item"]["progress_json"] is None
            assert terminated_keys == [f"rotation:{row['id']}"]
            assert not partial_dir.exists()

            # Retry cancelled job
            retry_res = await rotator.retry_job(f"rotation:{row['id']}")
            assert retry_res["item"]["status"] == "queued"
            assert retry_res["item"]["size_bytes"] == 2048
            assert retry_res["item"]["last_error"] is None
            await asyncio.sleep(0)

        asyncio.run(run_scenario())
        assert spawned_coros == ["import_started"]
    finally:
        svc_mod.settings.bind_db(None)
        test_db.close()


def test_static_asset_cache_busting_headers(tmp_path: Path, monkeypatch) -> None:
    cfg_dir = tmp_path / "config"
    media_dir = tmp_path / "media"
    (media_dir / "movies").mkdir(parents=True)
    (media_dir / "tv").mkdir(parents=True)
    cfg_dir.mkdir(parents=True)

    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("DB_PATH", str(cfg_dir / "drivearr.db"))
    monkeypatch.setenv("POSTER_CACHE_DIR", str(cfg_dir / "posters"))
    monkeypatch.setenv("LOCAL_LIBRARY_ROOT", str(media_dir))
    monkeypatch.setenv("ADMIN_PASSWORD", "")

    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    import app.main as main_mod

    main_mod.settings.reload_env()
    test_db = Database(cfg_dir / "drivearr.db")
    monkeypatch.setattr(main_mod, "scheduler", AsyncIOScheduler(timezone="UTC"))
    main_mod.settings.bind_db(test_db)
    main_mod.db = test_db

    try:
        with TestClient(main_mod.app) as client:
            res_idx = client.get("/")
            assert res_idx.status_code == 200
            assert "no-cache" in res_idx.headers.get("cache-control", "")
            assert f'<script type="module" src="/static/app.js?v={main_mod._ASSET_VERSION}"' in res_idx.text
            assert f"/static/styles.css?v={main_mod._ASSET_VERSION}" in res_idx.text
            assert f"/static/logo.svg?v={main_mod._ASSET_VERSION}" in res_idx.text

            for asset in ("/static/app.js", "/static/js/state.js", "/static/js/api.js", "/static/js/dom.js", "/static/logo.svg"):
                res_js = client.get(asset)
                assert res_js.status_code == 200
                assert "no-cache" in res_js.headers.get("cache-control", "")

            import xml.etree.ElementTree as ET

            logo_path = Path("app/static/logo.svg")
            logo_bytes = logo_path.read_bytes()
            assert len(logo_bytes) < 2048
            root = ET.fromstring(logo_bytes.decode("utf-8"))
            assert root.tag.endswith("svg")
            assert root.attrib.get("viewBox") == "0 0 64 64"
    finally:
        main_mod.settings.bind_db(None)
        test_db.close()


def test_jellyfin_public_url_and_local_jellyfin_item_ids(tmp_path: Path, monkeypatch) -> None:
    cfg_dir = tmp_path / "config"
    media_dir = tmp_path / "media"
    matched_dir = media_dir / "movies" / "Inception (2010)"
    unmatched_dir = media_dir / "movies" / "Unmatched (2025)"
    matched_dir.mkdir(parents=True)
    unmatched_dir.mkdir(parents=True)
    (matched_dir / "Inception (2010).mkv").write_bytes(b"video-bytes")
    (unmatched_dir / "Unmatched (2025).mkv").write_bytes(b"video-bytes")
    (media_dir / "tv").mkdir(parents=True)
    cfg_dir.mkdir(parents=True)

    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("DB_PATH", str(cfg_dir / "drivearr.db"))
    monkeypatch.setenv("POSTER_CACHE_DIR", str(cfg_dir / "posters"))
    monkeypatch.setenv("LOCAL_LIBRARY_ROOT", str(media_dir))
    monkeypatch.setenv("JELLYFIN_LIBRARY_ROOT", "/media")
    monkeypatch.setenv("RCLONE_REMOTE", "")
    monkeypatch.setenv("ADMIN_PASSWORD", "")

    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    import app.main as main_mod

    main_mod.settings.reload_env()
    test_db = Database(cfg_dir / "drivearr.db")
    monkeypatch.setattr(main_mod, "scheduler", AsyncIOScheduler(timezone="UTC"))
    main_mod.settings.bind_db(test_db)
    main_mod.db = test_db
    main_mod.jellyfin_client.db = test_db
    main_mod.rclone_client.db = test_db
    main_mod.poster_service.db = test_db
    main_mod.rotator.db = test_db

    async def fake_jf_test(*args, **kwargs):
        return {
            "url": "http://jellyfin:8096",
            "configured": True,
            "reachable": True,
            "authenticated": True,
            "server_id": "srv-abc123",
            "server_name": "MockJF",
            "version": "10.10.0",
            "error": None,
        }

    async def fake_jf_index(force_refresh: bool = False):
        return [
            {
                "Id": "jf-item-123",
                "Name": "Inception",
                "ProductionYear": 2010,
                "Type": "Movie",
                "Path": "/media/movies/Inception (2010)/Inception (2010).mkv",
                "UserData": {"Played": False},
            }
        ]

    monkeypatch.setattr(main_mod.jellyfin_client, "test_connection", fake_jf_test)
    monkeypatch.setattr(main_mod.jellyfin_client, "get_library_index", fake_jf_index)

    try:
        with TestClient(main_mod.app) as client:
            # 1. Invalid scheme rejected
            for bad_url in ("javascript:alert(1)", "ftp://jellyfin:8096", "jellyfin:8096"):
                res_bad = client.post("/api/settings", json={"jellyfin_public_url": bad_url})
                assert res_bad.status_code == 400
                assert "jellyfin_public_url" in res_bad.json()["detail"]

            # 2. Valid public URL persists with trailing slashes stripped
            res_ok = client.post(
                "/api/settings",
                json={"jellyfin_public_url": "https://jellyfin.tailnet.ts.net///"},
            )
            assert res_ok.status_code == 200

            s_get = client.get("/api/settings").json()
            assert s_get["jellyfin_public_url"] == "https://jellyfin.tailnet.ts.net"

            h_get = client.get("/api/health?deep=true").json()
            assert h_get["jellyfin_public_url"] == "https://jellyfin.tailnet.ts.net"
            assert h_get["jellyfin"]["server_id"] == "srv-abc123"

            # 3. Blank value clears public URL for auto host:8096 fallback
            res_clear = client.post("/api/settings", json={"jellyfin_public_url": ""})
            assert res_clear.status_code == 200
            assert client.get("/api/health").json()["jellyfin_public_url"] == ""

            # 4. Matched local items expose jellyfin_item_id
            lib = client.get("/api/local-library").json()
            by_folder = {item["folder_name"]: item for item in lib["items"]}
            assert by_folder["Inception (2010)"]["jellyfin_item_id"] == "jf-item-123"
            assert by_folder["Unmatched (2025)"]["jellyfin_item_id"] is None
    finally:
        main_mod.settings.bind_db(None)
        test_db.close()


def test_stream_token_signing_validation_expiry_and_tampering(tmp_path: Path, monkeypatch) -> None:
    import time

    from app.services.stream_service import (
        StreamTokenExpiredError,
        StreamTokenInvalidError,
        validate_stream_rel_path,
    )

    test_db, _, _, _, rotator, _, svc_mod = _setup_isolated_rotator(tmp_path, monkeypatch)
    try:
        # Path traversal & invalid hierarchy rejected
        for bad_rel in (
            "../secret.mkv",
            "Movies/../../etc/passwd",
            "/Movies/Show/ep.mkv",
            "Movies\\Film\\film.mkv",
            "Extras/Title/video.mkv",
            "Movies/NoFile",
        ):
            try:
                validate_stream_rel_path(bad_rel)
                assert False, f"Expected ValueError for {bad_rel!r}"
            except ValueError:
                pass

        valid_rel = "Movies/Arrival (2016)/Arrival (2016).mkv"
        token = rotator.stream.create_stream_token(valid_rel, session_epoch="3", ttl_hours=2)
        assert rotator.stream.verify_stream_token(token, expected_epoch="3") == valid_rel

        # Tampered signature -> StreamTokenInvalidError (403)
        payload_b64, sig_b64 = token.split(".", 1)
        tampered = f"{payload_b64}.{'A' if sig_b64[0] != 'A' else 'B'}{sig_b64[1:]}"
        try:
            rotator.stream.verify_stream_token(tampered, expected_epoch="3")
            assert False, "Expected StreamTokenInvalidError on tampered token"
        except StreamTokenInvalidError:
            pass

        # Mismatched session epoch -> StreamTokenInvalidError (403)
        try:
            rotator.stream.verify_stream_token(token, expected_epoch="4")
            assert False, "Expected StreamTokenInvalidError on epoch mismatch"
        except StreamTokenInvalidError:
            pass

        # Expired token -> StreamTokenExpiredError (410)
        monkeypatch.setattr(time, "time", lambda: 1000000.0)
        exp_token = rotator.stream.create_stream_token(valid_rel, session_epoch="3", ttl_hours=1)
        monkeypatch.setattr(time, "time", lambda: 1000000.0 + 3601.0)
        try:
            rotator.stream.verify_stream_token(exp_token, expected_epoch="3")
            assert False, "Expected StreamTokenExpiredError on expired token"
        except StreamTokenExpiredError:
            pass
    finally:
        svc_mod.settings.bind_db(None)
        test_db.close()


def test_stream_endpoints_range_proxy_natural_sort_and_m3u(tmp_path: Path, monkeypatch) -> None:
    import json
    import time

    import httpx
    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    import app.main as main_mod

    cfg_dir = tmp_path / "config"
    media_dir = tmp_path / "media"
    (media_dir / "movies").mkdir(parents=True)
    (media_dir / "tv").mkdir(parents=True)
    rclone_dir = cfg_dir / "rclone"
    rclone_dir.mkdir(parents=True)
    (rclone_dir / "rclone.conf").write_text("[remote_a]\ntype = drive\n", encoding="utf-8")

    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("DB_PATH", str(cfg_dir / "drivearr.db"))
    monkeypatch.setenv("POSTER_CACHE_DIR", str(cfg_dir / "posters"))
    monkeypatch.setenv("RCLONE_CONFIG", str(rclone_dir / "rclone.conf"))
    monkeypatch.setenv("LOCAL_LIBRARY_ROOT", str(media_dir))
    monkeypatch.setenv("RCLONE_REMOTE", "remote_a:Media")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "secretpass")

    main_mod.settings.reload_env()
    test_db = Database(cfg_dir / "drivearr.db")
    monkeypatch.setattr(main_mod, "scheduler", AsyncIOScheduler(timezone="UTC"))
    main_mod.settings.bind_db(test_db)
    main_mod.db = test_db
    main_mod.jellyfin_client.db = test_db
    main_mod.rclone_client.db = test_db
    main_mod.poster_service.db = test_db
    main_mod.rotator.db = test_db

    async def fake_run(cmd: str, *args: str, **kwargs):
        if cmd == "lsjson":
            return (
                0,
                json.dumps(
                    [
                        {"Path": "Season 10/Show S10E01.mkv", "Name": "Show S10E01.mkv", "Size": 300, "IsDir": False},
                        {"Path": "Season 2/Show S02E10.mkv", "Name": "Show S02E10.mkv", "Size": 200, "IsDir": False},
                        {"Path": "Season 2/Show S02E02.mkv", "Name": "Show S02E02.mkv", "Size": 100, "IsDir": False},
                        {"Path": "Season 2/poster.jpg", "Name": "poster.jpg", "Size": 50, "IsDir": False},
                    ]
                ),
                "",
            )
        return 0, "", ""

    recorded_upstream: list[tuple[str, str, str | None]] = []
    full_payload = b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"

    def mock_upstream_handler(request: httpx.Request) -> httpx.Response:
        rng = request.headers.get("range")
        recorded_upstream.append((request.method, str(request.url), rng))
        if rng == "bytes=10-19":
            chunk = full_payload[10:20]
            return httpx.Response(
                206,
                content=chunk if request.method != "HEAD" else b"",
                headers={
                    "Content-Type": "video/x-matroska",
                    "Content-Length": str(len(chunk)),
                    "Content-Range": f"bytes 10-19/{len(full_payload)}",
                    "Accept-Ranges": "bytes",
                },
            )
        return httpx.Response(
            200,
            content=full_payload if request.method != "HEAD" else b"",
            headers={
                "Content-Type": "video/x-matroska",
                "Content-Length": str(len(full_payload)),
                "Accept-Ranges": "bytes",
            },
        )

    async def fake_ensure_running() -> int:
        return 49152

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(mock_upstream_handler))
    monkeypatch.setattr(main_mod.rclone_client, "_run", fake_run)
    monkeypatch.setattr(main_mod.rotator.stream, "ensure_running", fake_ensure_running)
    monkeypatch.setattr(main_mod.rotator.stream, "_http_client", mock_client)

    try:
        with TestClient(main_mod.app) as client:
            target_show = "remote_a:Media/Shows/Andor (2022)"

            # 1. Auth required for stream-info and playlist.m3u
            assert client.get("/api/drive/stream-info", params={"remote_path": target_show}).status_code == 401
            assert client.get("/api/drive/playlist.m3u", params={"remote_path": target_show}).status_code == 401

            # Login as admin
            assert client.post("/api/login", json={"username": "admin", "password": "secretpass"}).status_code == 200

            # 2. stream-info naturally sorts episodes, builds host-aware URLs and iina:// URLs
            info_res = client.get(
                "/api/drive/stream-info",
                params={"remote_path": target_show},
                headers={"Host": "zorin:8098", "X-Forwarded-Proto": "http"},
            )
            assert info_res.status_code == 200
            info = info_res.json()
            assert info["title"] == "Andor (2022)"
            assert info["is_series"] is True
            assert [f["name"] for f in info["files"]] == [
                "Season 2/Show S02E02.mkv",
                "Season 2/Show S02E10.mkv",
                "Season 10/Show S10E01.mkv",
            ]
            first = info["files"][0]
            assert first["stream_url"].startswith("http://zorin:8098/api/stream/")
            assert first["iina_url"].startswith("iina://weblink?url=http%3A%2F%2Fzorin%3A8098%2Fapi%2Fstream%2F")
            assert info["playlist_url"] == "http://zorin:8098/api/drive/playlist.m3u?remote_path=remote_a%3AMedia%2FShows%2FAndor+%282022%29"

            # 3. playlist.m3u formatting and headers
            m3u_res = client.get(
                "/api/drive/playlist.m3u",
                params={"remote_path": target_show},
                headers={"Host": "192.168.1.35:8098"},
            )
            assert m3u_res.status_code == 200
            assert "audio/x-mpegurl" in m3u_res.headers.get("content-type", "")
            assert 'filename="Andor 2022.m3u"' in m3u_res.headers.get("content-disposition", "")
            lines = m3u_res.text.strip().splitlines()
            assert lines[0] == "#EXTM3U"
            assert lines[1] == "#EXTINF:-1,Season 2/Show S02E02.mkv"
            assert lines[2].startswith("http://192.168.1.35:8098/api/stream/")
            assert lines[3] == "#EXTINF:-1,Season 2/Show S02E10.mkv"
            assert lines[5] == "#EXTINF:-1,Season 10/Show S10E01.mkv"

            # 4. External player stream endpoint works WITHOUT cookies (Range -> 206, HEAD -> 200)
            client.cookies.clear()
            stream_path = first["stream_url"].replace("http://zorin:8098", "")
            range_res = client.get(stream_path, headers={"Range": "bytes=10-19"})
            assert range_res.status_code == 206
            assert range_res.content == full_payload[10:20]
            assert range_res.headers.get("content-range") == f"bytes 10-19/{len(full_payload)}"
            assert range_res.headers.get("accept-ranges") == "bytes"
            assert recorded_upstream[-1][0] == "GET"
            assert "127.0.0.1:49152/Shows/Andor%20%282022%29/Season%202/Show%20S02E02.mkv" in recorded_upstream[-1][1]
            assert recorded_upstream[-1][2] == "bytes=10-19"

            head_res = client.head(stream_path)
            assert head_res.status_code == 200
            assert head_res.headers.get("accept-ranges") == "bytes"
            assert recorded_upstream[-1][0] == "HEAD"

            # 5. Tampered -> 403, Expired -> 410
            assert client.get("/api/stream/invalid.sig/video.mkv").status_code == 403
            real_now = time.time()
            monkeypatch.setattr(time, "time", lambda: real_now - 7200.0)
            exp_tok = main_mod.rotator.stream.create_stream_token(
                "Shows/Andor (2022)/Season 2/Show S02E02.mkv",
                session_epoch="0",
                ttl_hours=1,
            )
            monkeypatch.setattr(time, "time", lambda: real_now)
            assert client.get(f"/api/stream/{exp_tok}/Show%20S02E02.mkv").status_code == 410
    finally:
        main_mod.settings.bind_db(None)
        test_db.close()


def test_get_remote_provider_info_mapping_and_fallback(tmp_path: Path, monkeypatch) -> None:
    import asyncio

    import app.rclone_client as rc_mod

    rclone_conf = tmp_path / "rclone.conf"
    rclone_conf.write_text(
        "[gdrive]\ntype = drive\n\n"
        "[od]\ntype = onedrive\n\n"
        "[b2remote]\ntype = b2\n\n"
        "[s3remote]\ntype = s3\n\n"
        "[mystery]\ntype = custom_unknown\n",
        encoding="utf-8",
    )

    s = Settings()
    monkeypatch.setenv("RCLONE_CONFIG", str(rclone_conf))
    s.reload_env()
    monkeypatch.setattr(rc_mod, "settings", s)

    client = RcloneClient()
    list_calls = 0

    async def fake_run(*args: str, **kwargs) -> tuple[int, str, str]:
        nonlocal list_calls
        list_calls += 1
        if args[:2] == ("listremotes", "--long"):
            return 0, "env_b2:        b2\n", ""
        return 1, "", "unexpected command"

    monkeypatch.setattr(client, "_run", fake_run)

    async def _run_checks() -> None:
        assert await client.get_remote_provider_info("gdrive:Entertainment") == ("Google Drive", "GDrive")
        assert await client.get_remote_provider_info("od:Media") == ("OneDrive", "OneDrive")
        assert await client.get_remote_provider_info("b2remote:Bucket") == ("Backblaze B2", "B2")
        assert await client.get_remote_provider_info("s3remote:Bucket") == ("S3", "S3")
        assert await client.get_remote_provider_info("mystery:Folder") == ("Cloud", "Cloud")
        assert await client.get_remote_provider_info("") == ("Cloud", "Cloud")
        assert await client.get_remote_provider_info("no_colon") == ("Cloud", "Cloud")
        assert list_calls == 0

        # Fallback to `rclone listremotes --long` when not present in rclone.conf, and verify caching
        assert await client.get_remote_provider_info("env_b2:Media") == ("Backblaze B2", "B2")
        assert await client.get_remote_provider_info("env_b2:Other") == ("Backblaze B2", "B2")
        assert list_calls == 1

        # Cache invalidation clears cached provider lookup
        await client.invalidate_cache()
        assert await client.get_remote_provider_info("env_b2:Media") == ("Backblaze B2", "B2")
        assert list_calls == 2

    asyncio.run(_run_checks())


def test_health_and_settings_expose_remote_provider(tmp_path: Path, monkeypatch) -> None:
    cfg_dir = tmp_path / "config"
    media_dir = tmp_path / "media"
    (media_dir / "movies").mkdir(parents=True)
    (media_dir / "tv").mkdir(parents=True)
    rclone_dir = cfg_dir / "rclone"
    rclone_dir.mkdir(parents=True)
    (rclone_dir / "rclone.conf").write_text(
        "[gdrive]\ntype = drive\n\n[my_b2]\ntype = b2\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("DB_PATH", str(cfg_dir / "drivearr.db"))
    monkeypatch.setenv("POSTER_CACHE_DIR", str(cfg_dir / "posters"))
    monkeypatch.setenv("RCLONE_CONFIG", str(rclone_dir / "rclone.conf"))
    monkeypatch.setenv("LOCAL_LIBRARY_ROOT", str(media_dir))
    monkeypatch.setenv("RCLONE_REMOTE", "")
    monkeypatch.setenv("ADMIN_PASSWORD", "")

    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    import app.main as main_mod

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
            return 0, "gdrive:\nmy_b2:\n", ""
        return 0, "", ""

    monkeypatch.setattr(main_mod.rclone_client, "_run", fake_run)

    try:
        with TestClient(main_mod.app) as client:
            h0 = client.get("/api/health").json()
            assert h0["remote_provider"] == "Cloud"
            assert h0["remote_provider_short"] == "Cloud"

            s0 = client.get("/api/settings").json()
            assert s0["remote_provider"] == "Cloud"
            assert s0["remote_provider_short"] == "Cloud"

            assert client.post("/api/settings", json={"rclone_remote": "gdrive:Entertainment"}).status_code == 200
            h1 = client.get("/api/health").json()
            assert h1["remote_provider"] == "Google Drive"
            assert h1["remote_provider_short"] == "GDrive"

            s1 = client.get("/api/settings").json()
            assert s1["remote_provider"] == "Google Drive"
            assert s1["remote_provider_short"] == "GDrive"

            assert client.post("/api/settings", json={"rclone_remote": "my_b2:Media"}).status_code == 200
            h2 = client.get("/api/health").json()
            assert h2["remote_provider"] == "Backblaze B2"
            assert h2["remote_provider_short"] == "B2"

            s2 = client.get("/api/settings").json()
            assert s2["remote_provider"] == "Backblaze B2"
            assert s2["remote_provider_short"] == "B2"
    finally:
        main_mod.settings.bind_db(None)
        test_db.close()


def test_jellyfin_url_subpath_and_public_url_variants(tmp_path: Path, monkeypatch) -> None:
    import asyncio

    import httpx

    import app.jellyfin_client as jf_mod
    import app.main as main_mod
    from app.jellyfin_client import JellyfinClient

    cfg_dir = tmp_path / "config"
    media_dir = tmp_path / "media"
    (media_dir / "movies").mkdir(parents=True)
    (media_dir / "tv").mkdir(parents=True)
    cfg_dir.mkdir(parents=True)

    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("DB_PATH", str(cfg_dir / "drivearr.db"))
    monkeypatch.setenv("POSTER_CACHE_DIR", str(cfg_dir / "posters"))
    monkeypatch.setenv("LOCAL_LIBRARY_ROOT", str(media_dir))
    monkeypatch.setenv("JELLYFIN_API_KEY", "test-jf-key")
    monkeypatch.setenv("ADMIN_PASSWORD", "")

    real_async_client = httpx.AsyncClient
    cases = [
        ("http://192.168.1.35:8096", "http://192.168.1.35:8096", ""),
        ("https://media.chitt.uk/", "https://media.chitt.uk", ""),
        ("https://example.com/jellyfin/", "https://example.com/jellyfin", "/jellyfin"),
    ]

    for raw_url, expected_base, expected_prefix in cases:
        recorded_requests: list[tuple[str, str]] = []

        def make_handler(prefix: str):
            def handler(request: httpx.Request) -> httpx.Response:
                recorded_requests.append((request.method, str(request.url)))
                path = request.url.path
                if path == f"{prefix}/System/Info/Public":
                    return httpx.Response(200, json={"Id": "srv-1", "ServerName": "Jellyfin", "Version": "10.9"})
                if path == f"{prefix}/System/Info":
                    return httpx.Response(200, json={"Id": "srv-1", "ServerName": "Jellyfin", "Version": "10.9"})
                if path == f"{prefix}/Users":
                    return httpx.Response(200, json=[{"Id": "u-admin", "Policy": {"IsAdministrator": True}}])
                if path == f"{prefix}/Users/u-admin/Items":
                    return httpx.Response(
                        200,
                        json={"Items": [{"Id": "item-1", "Path": "/media/movies/Inception (2010)/Inception.mkv"}]},
                    )
                if path == f"{prefix}/Items":
                    return httpx.Response(200, json={"Items": []})
                if path == f"{prefix}/Collections":
                    return httpx.Response(200, json={"Id": "col-1"})
                if path == f"{prefix}/Library/Refresh":
                    return httpx.Response(204)
                if path == f"{prefix}/Items/item-1/Images/Primary":
                    return httpx.Response(200, content=b"jpegbytes", headers={"content-type": "image/jpeg"})
                return httpx.Response(404, json={"error": f"unexpected path {path}"})

            return handler

        transport = httpx.MockTransport(make_handler(expected_prefix))

        class _MockAsyncClient:
            def __init__(self, *args, **kwargs):
                kwargs["transport"] = transport
                self._inner = real_async_client(*args, **kwargs)

            async def __aenter__(self):
                return await self._inner.__aenter__()

            async def __aexit__(self, exc_type, exc, tb):
                return await self._inner.__aexit__(exc_type, exc, tb)

        monkeypatch.setenv("JELLYFIN_URL", raw_url)
        monkeypatch.setenv("JELLYFIN_PUBLIC_URL", raw_url)
        main_mod.settings.reload_env()
        test_db = Database(cfg_dir / f"drivearr-{expected_prefix.strip('/') or 'root'}.db")
        main_mod.settings.bind_db(test_db)
        monkeypatch.setattr(jf_mod, "settings", main_mod.settings)
        monkeypatch.setattr(jf_mod.httpx, "AsyncClient", _MockAsyncClient)

        try:
            assert main_mod.settings.jellyfin_url == expected_base
            assert main_mod.settings.jellyfin_public_url == expected_base

            jf = JellyfinClient(test_db)
            assert jf.base_url == expected_base

            async def _exercise() -> None:
                status = await jf.test_connection()
                assert status["authenticated"] is True
                assert status["url"] == expected_base

                items = await jf.get_library_index(force_refresh=True)
                assert len(items) == 1 and items[0]["Id"] == "item-1"

                assert await jf.refresh_library() is True
                img = await jf.fetch_primary_image("item-1")
                assert img == (b"jpegbytes", "image/jpeg")

                sync_res = await jf.sync_leaving_soon("Leaving Soon", ["/media/movies/Inception (2010)"])
                assert sync_res["synced"] is True
                assert sync_res["added"] == 1

            asyncio.run(_exercise())

            assert any(u.startswith(f"{expected_base}/System/Info/Public") for _, u in recorded_requests)
            assert any(u.startswith(f"{expected_base}/System/Info") for _, u in recorded_requests)
            assert any(u.startswith(f"{expected_base}/Users/u-admin/Items") for _, u in recorded_requests)
            assert any(u == f"{expected_base}/Library/Refresh" for _, u in recorded_requests)
            assert any(u.startswith(f"{expected_base}/Items/item-1/Images/Primary") for _, u in recorded_requests)
            assert any(u.startswith(f"{expected_base}/Collections") for _, u in recorded_requests)
        finally:
            main_mod.settings.bind_db(None)
            test_db.close()

    # Settings validation & persistence for LAN, root, and subpath JELLYFIN_URL / JELLYFIN_PUBLIC_URL
    monkeypatch.setenv("JELLYFIN_URL", "")
    monkeypatch.setenv("JELLYFIN_PUBLIC_URL", "")
    main_mod.settings.reload_env()
    settings_db = Database(cfg_dir / "settings-urls.db")
    main_mod.settings.bind_db(settings_db)
    main_mod.db = settings_db
    main_mod.jellyfin_client.db = settings_db
    main_mod.rclone_client.db = settings_db
    main_mod.poster_service.db = settings_db
    main_mod.rotator.db = settings_db

    async def fake_jf_test(*args, **kwargs):
        return {"url": main_mod.settings.jellyfin_url, "configured": True, "reachable": True, "authenticated": True}

    monkeypatch.setattr(main_mod.jellyfin_client, "test_connection", fake_jf_test)

    try:
        from apscheduler.schedulers.asyncio import AsyncIOScheduler

        monkeypatch.setattr(main_mod, "scheduler", AsyncIOScheduler(timezone="UTC"))
        with TestClient(main_mod.app) as client:
            for invalid in ("https://", "ftp://example.com", "example.com/jellyfin"):
                assert client.post("/api/settings", json={"jellyfin_url": invalid}).status_code == 400
                assert client.post("/api/settings", json={"jellyfin_public_url": invalid}).status_code == 400

            for raw_url, expected_base, _ in cases:
                res = client.post(
                    "/api/settings",
                    json={"jellyfin_url": raw_url, "jellyfin_public_url": raw_url},
                )
                assert res.status_code == 200
                s_get = client.get("/api/settings").json()
                assert s_get["jellyfin_url"] == expected_base
                assert s_get["jellyfin_public_url"] == expected_base
                h_get = client.get("/api/health").json()
                assert h_get["jellyfin_public_url"] == expected_base
    finally:
        main_mod.settings.bind_db(None)
        settings_db.close()


def test_settings_neutral_defaults_and_precedence(tmp_path: Path, monkeypatch) -> None:
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True)
    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("DB_PATH", str(cfg_dir / "drivearr.db"))
    monkeypatch.setenv("POSTER_CACHE_DIR", str(cfg_dir / "posters"))

    for var in (
        "MIN_FREE_DISK_GIB",
        "RCLONE_REMOTE",
        "JELLYFIN_URL",
        "JELLYFIN_PUBLIC_URL",
        "JELLYFIN_LAN_URL",
        "JELLYFIN_LIBRARY_ROOT",
        "LOCAL_LIBRARY_ROOT",
    ):
        monkeypatch.delenv(var, raising=False)

    s = Settings()
    assert s.min_free_disk_gib == 20.0
    assert s.rclone_remote == ""
    assert s.jellyfin_url == ""
    assert s.jellyfin_public_url == ""
    assert s.jellyfin_lan_url == ""
    assert s.jellyfin_library_root == "/media"
    assert s.local_library_root == Path("/media")

    # Explicit env vars override neutral defaults
    monkeypatch.setenv("MIN_FREE_DISK_GIB", "75")
    monkeypatch.setenv("RCLONE_REMOTE", "gdrive:Entertainment")
    monkeypatch.setenv("JELLYFIN_URL", "http://jellyfin-12:8096/")
    monkeypatch.setenv("JELLYFIN_LIBRARY_ROOT", "/data/library/")
    s.reload_env()
    assert s.min_free_disk_gib == 75.0
    assert s.rclone_remote == "gdrive:Entertainment"
    assert s.jellyfin_url == "http://jellyfin-12:8096"
    assert s.jellyfin_library_root == "/data/library"

    # Explicit persisted DB settings take precedence over env vars and defaults
    db = Database(cfg_dir / "drivearr.db")
    try:
        db.set_settings(
            {
                "min_free_disk_gib": "150",
                "rclone_remote": "od:Media",
                "jellyfin_url": "https://media.example.com/",
                "jellyfin_library_root": "/mnt/jf/",
            }
        )
        s.bind_db(db)
        assert s.min_free_disk_gib == 150.0
        assert s.rclone_remote == "od:Media"
        assert s.jellyfin_url == "https://media.example.com"
        assert s.jellyfin_library_root == "/mnt/jf"
    finally:
        s.bind_db(None)
        db.close()


def test_verify_renamed_video_md5_and_duplicate_matching(tmp_path: Path, monkeypatch) -> None:
    import asyncio
    import hashlib
    import json

    local_dir = tmp_path / "Movie (2024)"
    local_dir.mkdir(parents=True)
    payload = b"identical-video-bytes-1234567890"
    local_file = local_dir / "Movie.2024.1080p.WEB-DL.mp4"
    local_file.write_bytes(payload)
    expected_md5 = hashlib.md5(payload).hexdigest().lower()

    rclone = RcloneClient()
    captured_lsjson_args: list[tuple[str, ...]] = []
    remote_entries: list[dict[str, object]] = [
        {
            "Path": "Movie (2024).mp4",
            "Name": "Movie (2024).mp4",
            "Size": len(payload),
            "Hashes": {"MD5": expected_md5},
            "IsDir": False,
        }
    ]

    async def fake_run(cmd: str, *args: str, **kwargs):
        assert cmd == "lsjson"
        captured_lsjson_args.append(args)
        return 0, json.dumps(remote_entries), ""

    monkeypatch.setattr(rclone, "_run", fake_run)

    # 1. Renamed .mp4 with identical byte size + MD5 passes automatically and uses --hash
    ok, msg = asyncio.run(rclone.verify_local_backed_up_on_remote(local_dir, "remote_a:Media/Movies/Movie (2024)"))
    assert ok is True, msg
    assert "--hash" in captured_lsjson_args[-1]

    # 2. Renamed .mp4 with identical byte size but DIFFERENT MD5 fails exact verification
    remote_entries[0] = {
        "Path": "Movie (2024).mp4",
        "Name": "Movie (2024).mp4",
        "Size": len(payload),
        "Hashes": {"MD5": "0" * 32},
        "IsDir": False,
    }
    ok_bad_md5, msg_bad_md5 = asyncio.run(
        rclone.verify_local_backed_up_on_remote(local_dir, "remote_a:Media/Movies/Movie (2024)")
    )
    assert ok_bad_md5 is False
    assert "Movie.2024.1080p.WEB-DL.mp4" in msg_bad_md5

    # 3. Hashless backend (e.g. SFTP/S3 multipart) matches 1-to-1 by size+ext without reusing one remote file twice
    local_dup = local_dir / "Movie.2024.copy.mp4"
    local_dup.write_bytes(payload)
    remote_entries[:] = [
        {
            "Path": "Movie (2024).mp4",
            "Name": "Movie (2024).mp4",
            "Size": len(payload),
            "IsDir": False,
        }
    ]
    ok_dup, _ = asyncio.run(
        rclone.verify_local_backed_up_on_remote(local_dir, "remote_a:Media/Movies/Movie (2024)")
    )
    assert ok_dup is False

    # Adding a second remote file of matching size+ext satisfies 1-to-1 matching
    remote_entries.append(
        {
            "Path": "Movie (2024) copy.mp4",
            "Name": "Movie (2024) copy.mp4",
            "Size": len(payload),
            "IsDir": False,
        }
    )
    ok_two, _ = asyncio.run(
        rclone.verify_local_backed_up_on_remote(local_dir, "remote_a:Media/Movies/Movie (2024)")
    )
    assert ok_two is True


def test_link_delete_remote_video_mismatch_confirmation_and_zero_video_guard(tmp_path: Path, monkeypatch) -> None:
    import json

    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    import app.main as main_mod

    cfg_dir = tmp_path / "config"
    media_dir = tmp_path / "media"
    movie_diff = media_dir / "movies" / "Heat (1995)"
    movie_empty = media_dir / "movies" / "NoRemoteVideo (2020)"
    movie_diff.mkdir(parents=True)
    movie_empty.mkdir(parents=True)
    (media_dir / "tv").mkdir(parents=True)
    cfg_dir.mkdir(parents=True)

    local_bytes = b"heat-local-1080p-bytes"
    remote_bytes = b"heat-remote-4k-larger-encode-bytes"
    (movie_diff / "Heat.1995.1080p.mkv").write_bytes(local_bytes)
    (movie_empty / "NoRemoteVideo.mkv").write_bytes(local_bytes)

    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("DB_PATH", str(cfg_dir / "drivearr.db"))
    monkeypatch.setenv("POSTER_CACHE_DIR", str(cfg_dir / "posters"))
    monkeypatch.setenv("LOCAL_LIBRARY_ROOT", str(media_dir))
    monkeypatch.setenv("RCLONE_REMOTE", "remote_a:Media")
    monkeypatch.setenv("ADMIN_PASSWORD", "")

    main_mod.settings.reload_env()
    test_db = Database(cfg_dir / "drivearr.db")
    monkeypatch.setattr(main_mod, "scheduler", AsyncIOScheduler(timezone="UTC"))
    main_mod.settings.bind_db(test_db)
    main_mod.db = test_db
    main_mod.jellyfin_client.db = test_db
    main_mod.rclone_client.db = test_db
    main_mod.poster_service.db = test_db
    main_mod.rotator.db = test_db

    async def fake_run(cmd: str, *args: str, **kwargs):
        if cmd == "lsjson":
            target = args[-1]
            if target == "remote_a:Media/Movies/Heat (1995) [4K]":
                return (
                    0,
                    json.dumps(
                        [
                            {
                                "Path": "Heat.1995.2160p.mkv",
                                "Name": "Heat.1995.2160p.mkv",
                                "Size": len(remote_bytes),
                                "IsDir": False,
                            }
                        ]
                    ),
                    "",
                )
            if target == "remote_a:Media/Movies/NoRemoteVideo (2020)":
                return (
                    0,
                    json.dumps(
                        [
                            {
                                "Path": "poster.jpg",
                                "Name": "poster.jpg",
                                "Size": 1234,
                                "IsDir": False,
                            }
                        ]
                    ),
                    "",
                )
        return 0, "", ""

    async def fake_jf_refresh(*args, **kwargs):
        return None

    async def fake_jf_sync(*args, **kwargs):
        return {"synced": False}

    monkeypatch.setattr(main_mod.rclone_client, "_run", fake_run)
    monkeypatch.setattr(main_mod.jellyfin_client, "refresh_library", fake_jf_refresh)
    monkeypatch.setattr(main_mod.rotator, "sync_leaving_soon", fake_jf_sync)

    try:
        with TestClient(main_mod.app) as client:
            # 1. Different-size remote video returns 409 remote_video_mismatch with video details
            res_409 = client.post(
                "/api/exports",
                json={
                    "local_folder_name": "Heat (1995)",
                    "media_type": "movie",
                    "post_action": "delete_local",
                    "conflict_mode": "link",
                    "target_drive_folder": "Heat (1995) [4K]",
                    "allow_remote_video_mismatch": False,
                },
            )
            assert res_409.status_code == 409
            body = res_409.json()
            assert body["code"] == "remote_video_mismatch"
            assert body["local_videos"] == [{"name": "Heat.1995.1080p.mkv", "size_bytes": len(local_bytes)}]
            assert body["remote_videos"] == [{"name": "Heat.1995.2160p.mkv", "size_bytes": len(remote_bytes)}]
            assert (movie_diff / "Heat.1995.1080p.mkv").is_file()

            # 2. Retrying with allow_remote_video_mismatch=True deletes local and logs to activity_log
            res_ok = client.post(
                "/api/exports",
                json={
                    "local_folder_name": "Heat (1995)",
                    "media_type": "movie",
                    "post_action": "delete_local",
                    "conflict_mode": "link",
                    "target_drive_folder": "Heat (1995) [4K]",
                    "allow_remote_video_mismatch": True,
                },
            )
            assert res_ok.status_code == 200
            item = res_ok.json()["item"]
            assert item["status"] == "completed"
            assert item["verified_remote"] == 0
            assert not movie_diff.exists()
            acts = test_db.list_activity(limit=5, event_type="export")
            assert any("Heat" in a["title"] and "Deleted locally" in a["details"] for a in acts)

            # 3. Hard-fail (400) when remote folder has zero non-empty video files, even if allow_remote_video_mismatch=True
            res_zero = client.post(
                "/api/exports",
                json={
                    "local_folder_name": "NoRemoteVideo (2020)",
                    "media_type": "movie",
                    "post_action": "delete_local",
                    "conflict_mode": "link",
                    "target_drive_folder": "NoRemoteVideo (2020)",
                    "allow_remote_video_mismatch": True,
                },
            )
            assert res_zero.status_code == 400
            assert "no non-empty video files" in res_zero.json()["detail"].lower()
            assert (movie_empty / "NoRemoteVideo.mkv").is_file()
    finally:
        main_mod.settings.bind_db(None)
        test_db.close()


def test_health_jellyfin_lan_url_exposure_and_settings(tmp_path: Path, monkeypatch) -> None:
    cfg_dir = tmp_path / "config"
    media_dir = tmp_path / "media"
    cfg_dir.mkdir(parents=True)
    (media_dir / "movies").mkdir(parents=True)
    (media_dir / "tv").mkdir(parents=True)

    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("DB_PATH", str(cfg_dir / "drivearr.db"))
    monkeypatch.setenv("POSTER_CACHE_DIR", str(cfg_dir / "posters"))
    monkeypatch.setenv("LOCAL_LIBRARY_ROOT", str(media_dir))
    monkeypatch.setenv("RCLONE_REMOTE", "")
    monkeypatch.setenv("ADMIN_PASSWORD", "")
    monkeypatch.delenv("JELLYFIN_LAN_URL", raising=False)
    monkeypatch.delenv("JELLYFIN_PUBLIC_URL", raising=False)
    monkeypatch.delenv("JELLYFIN_URL", raising=False)

    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    import app.main as main_mod

    main_mod.settings.reload_env()
    test_db = Database(cfg_dir / "drivearr.db")
    monkeypatch.setattr(main_mod, "scheduler", AsyncIOScheduler(timezone="UTC"))
    main_mod.settings.bind_db(test_db)
    main_mod.db = test_db
    main_mod.jellyfin_client.db = test_db
    main_mod.rclone_client.db = test_db
    main_mod.poster_service.db = test_db
    main_mod.rotator.db = test_db

    async def fake_jf_test(*args, **kwargs):
        return {"url": main_mod.settings.jellyfin_url, "configured": True, "reachable": True, "authenticated": True}

    monkeypatch.setattr(main_mod.jellyfin_client, "test_connection", fake_jf_test)

    try:
        with TestClient(main_mod.app) as client:
            # 1. Browser-reachable private/LAN/Tailscale/.local/localhost URLs are exposed cleanly
            exposed_cases = [
                ("http://192.168.1.35:8096/", "http://192.168.1.35:8096"),
                ("http://192.168.1.35:8096/jellyfin/?api_key=secret#frag", "http://192.168.1.35:8096/jellyfin"),
                ("http://user:pass@10.0.0.15:8096/", "http://10.0.0.15:8096"),
                ("http://172.16.0.10:8096", "http://172.16.0.10:8096"),
                ("http://172.31.255.254:8096/", "http://172.31.255.254:8096"),
                ("http://100.64.1.2:8096", "http://100.64.1.2:8096"),
                ("http://100.127.99.5:8096/", "http://100.127.99.5:8096"),
                ("http://media-box.local:8096/", "http://media-box.local:8096"),
                ("http://localhost:8096/", "http://localhost:8096"),
                ("http://127.0.0.1:8096/", "http://127.0.0.1:8096"),
                ("http://[::1]:8096/", "http://[::1]:8096"),
                ("http://[fd7a:115c:a1e0::1]:8096/", "http://[fd7a:115c:a1e0::1]:8096"),
            ]
            for raw_url, expected in exposed_cases:
                res = client.post("/api/settings", json={"jellyfin_url": raw_url, "jellyfin_lan_url": ""})
                assert res.status_code == 200
                h = client.get("/api/health").json()
                assert h["jellyfin_lan_url"] == expected, f"Expected {expected} for {raw_url}, got {h['jellyfin_lan_url']}"

            # 2. Docker-internal hostnames, public domains, and non-private IPs are NOT exposed
            hidden_cases = [
                "http://jellyfin:8096",
                "http://jellyfin-12:8096/",
                "https://media.chitt.uk",
                "http://172.15.0.1:8096",
                "http://172.32.0.1:8096",
                "http://100.63.255.254:8096",
                "http://100.128.0.1:8096",
                "http://0.0.0.0:8096",
            ]
            for raw_url in hidden_cases:
                res = client.post("/api/settings", json={"jellyfin_url": raw_url, "jellyfin_lan_url": ""})
                assert res.status_code == 200
                h = client.get("/api/health").json()
                assert h["jellyfin_lan_url"] == "", f"Expected hidden LAN URL for {raw_url}, got {h['jellyfin_lan_url']}"

            # 3. Invalid jellyfin_lan_url rejected
            for bad_url in ("javascript:alert(1)", "ftp://192.168.1.35:8096", "192.168.1.35:8096"):
                res_bad = client.post("/api/settings", json={"jellyfin_lan_url": bad_url})
                assert res_bad.status_code == 400
                assert "jellyfin_lan_url" in res_bad.json()["detail"]

            # 4. Explicit jellyfin_lan_url supplements Docker-internal jellyfin_url
            res_exp = client.post(
                "/api/settings",
                json={
                    "jellyfin_url": "http://jellyfin:8096",
                    "jellyfin_public_url": "https://media.chitt.uk/",
                    "jellyfin_lan_url": "http://192.168.1.35:8096/?api_key=leak",
                },
            )
            assert res_exp.status_code == 200
            h_exp = client.get("/api/health").json()
            assert h_exp["jellyfin_lan_url"] == "http://192.168.1.35:8096"
            assert h_exp["jellyfin_public_url"] == "https://media.chitt.uk"
            s_exp = client.get("/api/settings").json()
            assert s_exp["jellyfin_url"] == "http://jellyfin:8096"
            assert s_exp["jellyfin_lan_url"] == "http://192.168.1.35:8096/?api_key=leak"

            # 5. Explicit JELLYFIN_LAN_URL env var works when DB setting is not present
            test_db.close()
            test_db2 = Database(cfg_dir / "env-lan.db")
            monkeypatch.setenv("JELLYFIN_URL", "http://jellyfin:8096")
            monkeypatch.setenv("JELLYFIN_LAN_URL", "http://192.168.1.35:8096/")
            main_mod.settings.reload_env()
            main_mod.settings.bind_db(test_db2)
            main_mod.db = test_db2
            main_mod.jellyfin_client.db = test_db2
            main_mod.rclone_client.db = test_db2
            main_mod.poster_service.db = test_db2
            main_mod.rotator.db = test_db2
            test_db = test_db2
            assert client.get("/api/health").json()["jellyfin_lan_url"] == "http://192.168.1.35:8096"
    finally:
        main_mod.settings.bind_db(None)
        test_db.close()






