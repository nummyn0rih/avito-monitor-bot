from __future__ import annotations

import html
import logging

import httpx

from .fetcher import Item

log = logging.getLogger(__name__)


class TelegramNotifier:
    def __init__(self, token: str, *, client: httpx.AsyncClient | None = None) -> None:
        self._token = token
        self._client = client or httpx.AsyncClient(timeout=20)
        self._owns_client = client is None

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def send_item(self, chat_id: str, search_name: str, item: Item) -> bool:
        """Try sendPhoto, fall back to sendMessage if Telegram can't fetch the image
        (Avito CDN often blocks Telegram's hotlink, or returns a data: placeholder).
        Returns True if at least one variant was accepted."""
        caption = _format_caption(search_name, item)
        if item.image and item.image.startswith(("http://", "https://")):
            ok = await self._api(
                "sendPhoto",
                {
                    "chat_id": chat_id,
                    "photo": item.image,
                    "caption": caption,
                    "parse_mode": "HTML",
                },
            )
            if ok:
                return True
            log.info(
                "sendPhoto rejected (likely Avito hotlink block); retrying as sendMessage"
            )
        return await self._api(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": caption,
                "parse_mode": "HTML",
                "disable_web_page_preview": False,
            },
        )

    async def send_text(self, chat_id: str, text: str) -> bool:
        return await self._api(
            "sendMessage",
            {"chat_id": chat_id, "text": text, "parse_mode": "HTML"},
        )

    async def _api(self, method: str, payload: dict) -> bool:
        url = f"https://api.telegram.org/bot{self._token}/{method}"
        try:
            resp = await self._client.post(url, json=payload)
        except httpx.HTTPError as exc:
            log.warning("telegram %s network error: %s", method, exc)
            return False
        if resp.status_code != 200:
            log.warning(
                "telegram %s failed: HTTP %s, body=%s",
                method,
                resp.status_code,
                resp.text[:300],
            )
            return False
        return True


def _format_caption(search_name: str, item: Item) -> str:
    title = html.escape(item.title)
    location = html.escape(item.location) if item.location else ""
    search = html.escape(search_name)
    price = f"{item.price:,} ₽".replace(",", " ") if item.price else "цена не указана"

    lines = [
        f"🆕 <b>{title}</b>",
        f"💰 {price}",
    ]
    if location:
        lines.append(f"📍 {location}")
    lines.append(f'🔗 <a href="{item.url}">Открыть на Авито</a>')
    lines.append(f"🔎 <i>{search}</i>")
    return "\n".join(lines)
