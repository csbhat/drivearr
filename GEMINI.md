# drivearr — Project Guidelines

## Overview & Stack
- **Purpose:** Self-hosted media rotation and cloud streaming web app (Google Drive, OneDrive, etc. ↔ local Jellyfin storage).
- **Backend:** Python, FastAPI, SQLite, `rclone`.
- **Frontend:** Vanilla HTML, CSS, and JavaScript served by FastAPI (`index.html`, `styles.css`, `app.js`, `modals.js`, `drive_tab.js`). Do **not** convert the project to React, TypeScript, or Node.js.
- **Runtime:** Docker Compose on Zorin OS (port `8098`).

## Key Architecture & Features
- Preserve the existing `app/` layout and API contracts.
- Keep cloud remotes dynamic (never hardcode a single remote).
- Maintain support for:
  - Signed URL streaming (`StreamService`), HTTP `Range` proxying, M3U playlists, and external player links.
  - Media actions: Import, Stream, Watch, Manage, and Export (including "Link existing Drive copy").
  - Jellyfin integration, storage free-space checks, and rotation status/expiry rules.

## Workflow & Git Guardrails
- **`main` is protected:** Never commit experimental or unverified changes directly to `main`. Work on feature/UI branches (e.g., `ui-sandbox`, `feat/<name>`).
- **AI Studio UI handoffs:** When integrating UI files exported from Google AI Studio, only pull in the relevant frontend files (`static/`, templates) and ignore any Node/TypeScript preview scaffolding (`tsconfig.json`, `metadata.json`, mock dev server files).
- **Secrets:** Never read, log, or commit `.env`, `rclone.conf`, `*.db`/`*.sqlite3`, `compose.override.yml`, `config/`, or `data/`.

## Verification Commands
Run these after making changes and before committing:

```bash
# 1. Run test suite
.venv/bin/pytest tests/test_drivearr.py -v

# 2. Rebuild and verify container locally (port 8098)
docker compose up -d --build

