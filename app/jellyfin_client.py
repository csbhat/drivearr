from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any

import httpx

from .config import MEDIA_TYPE_MAP, settings
from .db import Database

logger = logging.getLogger("drivearr.jellyfin")
_YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def extract_year_from_name(text: str | None) -> int | None:
    if not text:
        return None
    m = _YEAR_RE.search(text)
    return int(m.group(1)) if m else None


class JellyfinClient:
    """Async Jellyfin REST API client for library refresh, item lookup, and BoxSet management."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self._index_cache: tuple[float, list[dict[str, Any]]] | None = None
        self._index_lock = asyncio.Lock()
        self._user_id: str | None = None

    @property
    def base_url(self) -> str:
        return settings.jellyfin_url.strip().rstrip("/")

    @staticmethod
    def _join_url(base_url: str, path: str) -> str:
        clean_base = base_url.strip().rstrip("/")
        clean_path = path.lstrip("/")
        return f"{clean_base}/{clean_path}" if clean_path else clean_base

    def _url(self, path: str, base_url: str | None = None) -> str:
        base = base_url if base_url is not None else self.base_url
        return self._join_url(base, path)

    def get_api_key(self) -> str:
        db_key = self.db.get_setting("jellyfin_api_key", "").strip()
        return db_key or settings.jellyfin_api_key

    def is_configured(self) -> bool:
        return bool(self.base_url and self.get_api_key())

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f'MediaBrowser Token="{self.get_api_key()}"',
            "Accept": "application/json",
        }

    def invalidate_cache(self) -> None:
        self._index_cache = None
        self._user_id = None

    async def test_connection(
        self,
        *,
        url_override: str | None = None,
        api_key_override: str | None = None,
    ) -> dict[str, Any]:
        target_url = (url_override if url_override is not None else self.base_url).strip().rstrip("/")
        api_key = (api_key_override if api_key_override is not None else self.get_api_key()).strip()
        result: dict[str, Any] = {
            "url": target_url,
            "configured": bool(target_url and api_key),
            "reachable": False,
            "authenticated": False,
            "server_id": None,
            "server_name": None,
            "version": None,
            "error": None,
        }
        if not target_url:
            result["error"] = "Jellyfin URL not configured"
            return result
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                pub = await client.get(self._url("/System/Info/Public", target_url))
                if pub.status_code < 400:
                    result["reachable"] = True
                    data = pub.json()
                    result["server_id"] = data.get("Id")
                    result["server_name"] = data.get("ServerName")
                    result["version"] = data.get("Version")
                if not api_key:
                    result["error"] = "Jellyfin API key not configured"
                    return result
                headers = {
                    "Authorization": f'MediaBrowser Token="{api_key}"',
                    "Accept": "application/json",
                }
                auth_resp = await client.get(self._url("/System/Info", target_url), headers=headers)
                if auth_resp.status_code == 200:
                    result["authenticated"] = True
                    data = auth_resp.json()
                    result["server_id"] = data.get("Id") or result["server_id"]
                    result["server_name"] = data.get("ServerName") or result["server_name"]
                    result["version"] = data.get("Version") or result["version"]
                else:
                    result["error"] = f"Auth check returned HTTP {auth_resp.status_code}"
        except Exception as exc:
            result["error"] = str(exc)
        return result

    async def refresh_library(self) -> bool:
        if not self.is_configured():
            return False
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(self._url("/Library/Refresh"), headers=self._headers())
                resp.raise_for_status()
            return True
        except Exception as exc:
            logger.warning("Failed to trigger Jellyfin library refresh: %s", exc)
            return False

    async def _get_admin_user_id(self, client: httpx.AsyncClient) -> str | None:
        """Resolve and cache the primary Jellyfin UserId (configured override or first admin user)."""
        if settings.jellyfin_user_id:
            self._user_id = settings.jellyfin_user_id
            return self._user_id
        if self._user_id:
            return self._user_id
        try:
            resp = await client.get(self._url("/Users"), headers=self._headers())
            resp.raise_for_status()
            users = resp.json()
            if isinstance(users, list) and users:
                chosen = next(
                    (u for u in users if isinstance(u, dict) and u.get("Policy", {}).get("IsAdministrator")),
                    users[0],
                )
                uid = str(chosen.get("Id") or "").strip()
                if uid:
                    self._user_id = uid
                    return uid
        except Exception as exc:
            logger.debug("Failed to resolve Jellyfin user ID: %s", exc)
        return None

    async def _fetch_library_items(self, client: httpx.AsyncClient) -> list[dict[str, Any]]:
        params: dict[str, str] = {
            "Recursive": "true",
            "IncludeItemTypes": "Movie,Series",
            "Fields": "Path,Overview,UserData",
        }
        user_id = await self._get_admin_user_id(client)
        endpoint = f"/Users/{user_id}/Items" if user_id else "/Items"
        resp = await client.get(
            self._url(endpoint),
            headers=self._headers(),
            params=params,
        )
        resp.raise_for_status()
        payload = resp.json()
        return payload.get("Items", [])

    async def get_library_index(self, force_refresh: bool = False) -> list[dict[str, Any]]:
        """Fetch and briefly cache Jellyfin Movies & Series metadata for path/title matching."""
        if not self.is_configured():
            return []
        now = time.monotonic()
        async with self._index_lock:
            if not force_refresh and self._index_cache and (now - self._index_cache[0]) < 60.0:
                return self._index_cache[1]
            try:
                async with httpx.AsyncClient(timeout=15.0) as client:
                    items = await self._fetch_library_items(client)
                self._index_cache = (time.monotonic(), items)
                return items
            except Exception as exc:
                logger.warning("Failed to fetch Jellyfin library index: %s", exc)
                return self._index_cache[1] if self._index_cache else []

    @staticmethod
    def _norm_name(text: str) -> str:
        return _NON_ALNUM_RE.sub(" ", text.lower()).strip()

    @classmethod
    def match_library_item(
        cls,
        items: list[dict[str, Any]],
        *,
        jellyfin_paths: list[str] | None = None,
        media_type: str | None = None,
        title_hint: str | None = None,
        folder_name: str | None = None,
    ) -> dict[str, Any] | None:
        for jf_path in jellyfin_paths or []:
            target = jf_path.rstrip("/")
            target_prefix = f"{target}/"
            for item in items:
                raw_path = str(item.get("Path") or "").rstrip("/")
                if raw_path and (raw_path == target or raw_path.startswith(target_prefix)):
                    return item

        if not title_hint and not folder_name:
            return None

        expected_type = MEDIA_TYPE_MAP[media_type]["jellyfin_type"] if media_type in MEDIA_TYPE_MAP else None
        raw_hint = title_hint or folder_name or ""
        target_year = extract_year_from_name(folder_name or raw_hint)
        norm_target = cls._norm_name(_YEAR_RE.sub(" ", raw_hint))
        if not norm_target:
            return None

        for item in items:
            if expected_type and item.get("Type") != expected_type:
                continue
            item_norm = cls._norm_name(str(item.get("Name") or ""))
            if item_norm != norm_target:
                continue
            item_year = item.get("ProductionYear")
            if target_year is not None:
                if not item_year or abs(int(item_year) - target_year) > 1:
                    continue
            return item
        return None

    async def fetch_primary_image(self, item_id: str, max_width: int = 300) -> tuple[bytes, str] | None:
        if not self.is_configured() or not item_id:
            return None
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.get(
                    self._url(f"/Items/{item_id}/Images/Primary"),
                    headers=self._headers(),
                    params={"maxWidth": str(max_width)},
                )
                if resp.status_code == 200 and resp.content:
                    ctype = resp.headers.get("content-type", "image/jpeg").split(";")[0].strip()
                    return resp.content, ctype
        except Exception as exc:
            logger.debug("Failed to fetch Jellyfin image for %s: %s", item_id, exc)
        return None

    @staticmethod
    def _match_item_id(items: list[dict[str, Any]], jellyfin_path: str) -> str | None:
        target = jellyfin_path.rstrip("/")
        target_prefix = f"{target}/"
        for item in items:
            raw_path = str(item.get("Path") or "").rstrip("/")
            if not raw_path:
                continue
            if raw_path == target or raw_path.startswith(target_prefix):
                return str(item["Id"])
        return None

    async def find_leaving_soon_collection(self, client: httpx.AsyncClient, name: str) -> dict[str, Any] | None:
        resp = await client.get(
            self._url("/Items"),
            headers=self._headers(),
            params={
                "Recursive": "true",
                "IncludeItemTypes": "BoxSet",
                "SearchTerm": name,
            },
        )
        resp.raise_for_status()
        target = name.strip().lower()
        for item in resp.json().get("Items", []):
            if str(item.get("Name", "")).strip().lower() == target:
                return item
        return None

    async def sync_leaving_soon(
        self,
        collection_name: str,
        desired_paths: list[str],
    ) -> dict[str, Any]:
        """Maintain the Jellyfin 'Leaving Soon' BoxSet to match desired_paths."""
        if not self.is_configured():
            return {
                "synced": False,
                "reason": "JELLYFIN_API_KEY not configured",
                "matched_paths": {},
                "added": 0,
                "removed": 0,
                "members": 0,
            }

        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                all_items = await self._fetch_library_items(client)
                matched_paths: dict[str, str] = {}
                desired_ids: set[str] = set()
                for jf_path in desired_paths:
                    item_id = self._match_item_id(all_items, jf_path)
                    if item_id:
                        matched_paths[jf_path] = item_id
                        desired_ids.add(item_id)

                collection = await self.find_leaving_soon_collection(client, collection_name)
                added = 0
                removed = 0
                collection_id: str | None = str(collection["Id"]) if collection else None

                if collection_id is None:
                    if desired_ids:
                        resp = await client.post(
                            self._url("/Collections"),
                            headers=self._headers(),
                            params={
                                "Name": collection_name,
                                "Ids": ",".join(sorted(desired_ids)),
                                "IsLocked": "false",
                            },
                        )
                        resp.raise_for_status()
                        collection_id = str(resp.json().get("Id", ""))
                        added = len(desired_ids)
                else:
                    user_id = await self._get_admin_user_id(client)
                    member_params: dict[str, str] = {"ParentId": collection_id, "Fields": "Path"}
                    if user_id:
                        member_params["UserId"] = user_id
                    else:
                        member_params["Recursive"] = "true"
                        member_params["IncludeItemTypes"] = "Movie,Series"
                    members_resp = await client.get(
                        self._url("/Items"),
                        headers=self._headers(),
                        params=member_params,
                    )
                    members_resp.raise_for_status()
                    current_ids = {str(m["Id"]) for m in members_resp.json().get("Items", []) if m.get("Id")}

                    to_add = sorted(desired_ids - current_ids)
                    to_remove = sorted(current_ids - desired_ids)

                    if to_add:
                        add_resp = await client.post(
                            self._url(f"/Collections/{collection_id}/Items"),
                            headers=self._headers(),
                            params={"Ids": ",".join(to_add)},
                        )
                        add_resp.raise_for_status()
                        added = len(to_add)

                    if to_remove:
                        del_resp = await client.delete(
                            self._url(f"/Collections/{collection_id}/Items"),
                            headers=self._headers(),
                            params={"Ids": ",".join(to_remove)},
                        )
                        del_resp.raise_for_status()
                        removed = len(to_remove)

                return {
                    "synced": True,
                    "collection_id": collection_id,
                    "matched_paths": matched_paths,
                    "added": added,
                    "removed": removed,
                    "members": len(desired_ids),
                }
        except Exception as exc:
            logger.warning("Failed to sync Leaving Soon collection: %s", exc)
            return {
                "synced": False,
                "reason": str(exc),
                "matched_paths": {},
                "added": 0,
                "removed": 0,
                "members": 0,
            }
