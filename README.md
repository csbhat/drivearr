<p align="center">
  <img src="app/static/logo.svg" alt="Drivearr Logo" width="72" height="72" />
</p>

# Drivearr

**Drivearr** is a self-hosted media rotation manager for Jellyfin + rclone remotes (Google Drive, OneDrive, S3, or any rclone-supported backend). Keep your hot local `/media` library lean by browsing your cloud catalog, pulling titles down with configurable TTL expiration timers, pushing local titles up with size/count verification, syncing Jellyfin's *Leaving Soon* collection, and caching TMDB/Jellyfin artwork locally.

## Features

- **Two-Tab Unified UI (`Local` & `Drive`)**: View active rotations, local-only folders, backed-up titles, and your full remote catalog with in-place search, filtering, sorting, and bulk actions.
- **TTL & Expiry Automation**: Assign 14d/30d/custom expiration dates, pause expiry ("Pin"), auto-shorten watched items, and guard free disk space with optional oldest-first eviction.
- **Safe Remote Operations**: Upload-then-verify exports, verified local deletions (`rclone lsjson` size/file verification), and instant in-place remote folder renames/deletes.
- **TMDB & Jellyfin Metadata Caching**: Strict `movie_` vs. `tv_` namespace isolation, multi-season TV show hierarchy support (`Show Name (Year)/Season XX/S01E01`), local `poster.jpg`/`folder.jpg`/`.nfo` fallback, and one-click **Refresh Metadata**.
- **`*arr`-Style Docker Deployment**: Standardized `/config` and `/media` volumes, `PUID`/`PGID` privilege drop via `gosu`, and an in-UI **Settings** modal persisted in `/config/drivearr.db`.

## Quick Start (`compose.yml`)

```yaml
services:
  drivearr:
    image: ghcr.io/OWNER/drivearr:latest
    container_name: drivearr
    environment:
      - PUID=1000
      - PGID=1000
      - TZ=UTC
    ports:
      - "8098:8098"
    volumes:
      - ./config:/config
      - /path/to/media:/media
    restart: unless-stopped
```

1. Place your existing `rclone.conf` at `./config/rclone/rclone.conf`.
2. Ensure your local media directory contains `movies/` and `tv/` subdirectories under `/media`.
3. Start the container with `docker compose up -d` and open `http://localhost:8098`.
4. Click **Settings** in the header to configure:
   - **Connections**: Choose a detected rclone remote (parent containing `Movies/` and `Shows/`), Jellyfin URL/API key, and optional TMDB API key.
   - **Rotation & Storage**: `Leaving Soon` collection window, watched auto-shorten days, min free disk reserve, concurrent jobs, and bandwidth limit.
   - **Notifications**: Discord, ntfy, generic webhook, or Telegram alerts.
   - **Authentication**: Enable login protection and set an admin username/password persisted in `/config`.

## Volumes & Environment Variables

| Mount / Env | Default | Purpose |
| :--- | :--- | :--- |
| `/config` | Required | Stores `drivearr.db`, cached posters (`/config/posters`), `.session_secret`, and `rclone/rclone.conf`. |
| `/media` | Required | Local media root mapped to `movies/` and `tv/` subfolders. |
| `PUID` / `PGID` | `1000` / `1000` | UID/GID used inside the container for `/config` and `/media` file permissions. |
| `TZ` | `UTC` | Timezone used for expiry schedules and activity timestamps. |

> **Migrating from `rotator.db`:** Copy your existing `rotator.db` (and `posters/`) into your Drivearr `/config` mount before first boot. Drivearr automatically creates a `.bak` backup, migrates `rotator.db` -> `drivearr.db`, and remaps legacy `local_path` prefixes under `/movies/` and `/tv/` to `LOCAL_LIBRARY_ROOT` (`/media`).

## Development & Tests

```bash
pip install -r requirements.txt pytest
pytest
```
