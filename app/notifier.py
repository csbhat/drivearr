from __future__ import annotations

import html
import logging
from urllib.parse import urlparse

import httpx

from .config import settings

logger = logging.getLogger("drivearr.notifier")

_DISCORD_COLORS = {
    "urgent": 0xEF4444,
    "high": 0xEF4444,
    "low": 0x38BDF8,
    "default": 0x6366F1,
}


def is_notification_configured() -> bool:
    return bool(settings.webhook_url or (settings.telegram_bot_token and settings.telegram_chat_id))


def _is_discord_webhook(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    return (host == "discord.com" or host == "discordapp.com" or host.endswith(".discord.com")) and (
        "/api/webhooks/" in parsed.path.lower()
    )


def _is_ntfy_endpoint(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    return "ntfy" in host or "/ntfy" in parsed.path.lower()


async def send_notification(
    title: str,
    message: str,
    priority: str = "default",
    *,
    webhook_url: str | None = None,
    telegram_bot_token: str | None = None,
    telegram_chat_id: str | None = None,
) -> bool:
    """Send notification to configured webhook (ntfy, Discord, generic POST) and/or Telegram safely."""
    target_webhook = (webhook_url if webhook_url is not None else settings.webhook_url).strip()
    tg_token = (telegram_bot_token if telegram_bot_token is not None else settings.telegram_bot_token).strip()
    tg_chat = (telegram_chat_id if telegram_chat_id is not None else settings.telegram_chat_id).strip()

    if not target_webhook and not (tg_token and tg_chat):
        return False

    clean_priority = (priority or "default").strip().lower()
    delivered = False

    async with httpx.AsyncClient(timeout=5.0) as client:
        if target_webhook:
            try:
                safe_title = title.replace("\r", " ").replace("\n", " ").strip()[:250]
                if _is_discord_webhook(target_webhook):
                    resp = await client.post(
                        target_webhook,
                        json={
                            "embeds": [
                                {
                                    "title": safe_title[:256],
                                    "description": message[:4000],
                                    "color": _DISCORD_COLORS.get(clean_priority, 0x6366F1),
                                }
                            ]
                        },
                    )
                elif _is_ntfy_endpoint(target_webhook):
                    resp = await client.post(
                        target_webhook,
                        content=message.encode("utf-8"),
                        headers={
                            "Title": safe_title,
                            "Priority": clean_priority,
                            "Tags": "drivearr",
                        },
                    )
                else:
                    resp = await client.post(
                        target_webhook,
                        json={
                            "title": safe_title,
                            "message": message,
                            "priority": clean_priority,
                        },
                        headers={
                            "Title": safe_title,
                            "Priority": clean_priority,
                        },
                    )
                resp.raise_for_status()
                delivered = True
            except Exception as exc:
                logger.warning("Webhook notification failed (%s): %s", target_webhook, exc)

        if tg_token and tg_chat:
            try:
                tg_url = f"https://api.telegram.org/bot{tg_token}/sendMessage"
                text = f"<b>{html.escape(title)}</b>\n{html.escape(message)}"
                resp = await client.post(
                    tg_url,
                    json={
                        "chat_id": tg_chat,
                        "text": text[:4096],
                        "parse_mode": "HTML",
                        "disable_web_page_preview": True,
                    },
                )
                resp.raise_for_status()
                delivered = True
            except Exception as exc:
                logger.warning("Telegram notification failed: %s", exc)

    return delivered
