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

## Quick Start

1. **Generate `rclone.conf` on your host** (if you don't already have one):
   ```bash
   docker run --rm -it -v ./config/rclone:/config/rclone rclone/rclone:1.76.0 config
   ```
   > **Tip:** Keep `/config/rclone` mounted read-write (default under `./config:/config`) when using OAuth remotes such as Google Drive or OneDrive so `rclone` can persist refreshed tokens. Read-only `:ro` mounts are also supported safely if your backend does not refresh tokens.

2. **Start Drivearr** (`compose.yml`):
   ```yaml
   services:
     drivearr:
       image: ghcr.io/OWNER/drivearr:latest
       container_name: drivearr
       environment:
         - PUID=1000
         - PGID=1000
         - TZ=UTC
         - JELLYFIN_URL=http://jellyfin:8096
         - JELLYFIN_LIBRARY_ROOT=/media
         - MIN_FREE_DISK_GIB=20
       ports:
         - "8098:8098"
       volumes:
         - ./config:/config
         - /path/to/media:/media
       restart: unless-stopped
   ```
   ```bash
   docker compose up -d
   ```

3. **Open `http://localhost:8098` → Settings → Connections**:
   - Click your detected rclone remote chip and **Test / List Folders** to pick your remote root (containing `Movies/` and `Shows/`).
   - Set **Jellyfin URL** (e.g., `http://jellyfin:8096` on the same Docker network, or `http://host.docker.internal:8096` for native macOS or host-network Jellyfin), **Jellyfin API Key**, and **Jellyfin Library Mount Root** (e.g., `/media` or `/data/library` as seen by Jellyfin).

## Volumes & Environment Variables

| Mount / Env | Default | Purpose |
| :--- | :--- | :--- |
| `/config` | Required | Stores `drivearr.db`, cached posters (`/config/posters`), `.session_secret`, and `rclone/rclone.conf`. |
| `/media` | Required | Local media root mapped to `movies/` and `tv/` subfolders. |
| `PUID` / `PGID` | `1000` / `1000` | UID/GID used inside the container for `/config` and `/media` file permissions. |
| `TZ` | `UTC` | Timezone used for expiry schedules and activity timestamps. |
| `JELLYFIN_URL` | `http://jellyfin:8096` (compose) / `""` (app) | Jellyfin API base URL (supports root domains and `/jellyfin` subpaths). |
| `JELLYFIN_LIBRARY_ROOT` | `/media` | Library mount root inside Jellyfin (for path matching and *Leaving Soon* sync). |
| `RCLONE_REMOTE` | `""` | Remote root prefix (e.g. `gdrive:Media`), configurable in **Settings → Connections**. |
| `MIN_FREE_DISK_GIB` | `20` | Minimum free disk reserve (GiB) before warnings / optional auto-eviction. |

> **Migrating from `rotator.db`:** Copy your existing `rotator.db` (and `posters/`) into your Drivearr `/config` mount before first boot. Drivearr automatically creates a `.bak` backup, migrates `rotator.db` -> `drivearr.db`, and remaps legacy `local_path` prefixes under `/movies/` and `/tv/` to `LOCAL_LIBRARY_ROOT` (`/media`).

## Development & Tests

```bash
pip install -r requirements.txt pytest
pytest
```
