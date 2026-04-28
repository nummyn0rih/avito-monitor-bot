from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from playwright.async_api import (
    Browser,
    BrowserContext,
    Error as PlaywrightError,
    Page,
    TimeoutError as PlaywrightTimeoutError,
    async_playwright,
)

log = logging.getLogger(__name__)

_AVITO_ORIGIN = "https://www.avito.ru"
# Fresh-ish desktop UA. Playwright's Chromium already emits matching Client Hints.
_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)
_PRICE_RE = re.compile(r"[\d  \s]+")


# Substrings (all lower-case) that identify Avito's anti-bot / captcha stubs.
_STUB_MARKERS = (
    "доступ ограничен",
    "проблема с ip",
    "captcha",
    "firewall",
    "подозрительн",
)


class AvitoFetchError(Exception):
    """Browser failed to load the page or Avito served an anti-bot stub."""


class AvitoParseError(Exception):
    """Page loaded but no recognisable item cards were found."""


@dataclass(frozen=True)
class Item:
    id: str
    title: str
    price: int | None
    url: str
    image: str | None
    location: str
    posted_at: datetime | None = None  # not easily available from DOM; kept for API compat


class AvitoFetcher:
    """Reusable Playwright browser. Share one instance across searches."""

    def __init__(
        self,
        *,
        headless: bool = True,
        nav_timeout_ms: int = 30_000,
        selector_timeout_ms: int = 20_000,
        storage_state_path: Path | None = None,
    ) -> None:
        self._headless = headless
        self._nav_timeout = nav_timeout_ms
        self._selector_timeout = selector_timeout_ms
        self._storage_state_path = storage_state_path
        self._pw = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None

    async def __aenter__(self) -> "AvitoFetcher":
        self._pw = await async_playwright().start()
        self._browser = await self._pw.chromium.launch(
            headless=self._headless,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
            ],
        )
        ctx_kwargs: dict[str, Any] = dict(
            user_agent=_UA,
            locale="ru-RU",
            viewport={"width": 1366, "height": 800},
            extra_http_headers={"Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8"},
        )
        if (
            self._storage_state_path
            and self._storage_state_path.exists()
            and self._storage_state_path.stat().st_size > 0
        ):
            ctx_kwargs["storage_state"] = str(self._storage_state_path)
            log.info("loaded session state from %s", self._storage_state_path)
        self._context = await self._browser.new_context(**ctx_kwargs)
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        try:
            if self._context is not None:
                await self._context.close()
            if self._browser is not None:
                await self._browser.close()
        finally:
            if self._pw is not None:
                await self._pw.stop()

    async def save_storage_state(self, path: Path) -> None:
        if self._context is None:
            raise RuntimeError("AvitoFetcher must be used as an async context manager")
        path.parent.mkdir(parents=True, exist_ok=True)
        # Atomic write: cookies file shouldn't end up half-written if we crash.
        tmp = path.with_suffix(path.suffix + ".tmp")
        await self._context.storage_state(path=str(tmp))
        tmp.replace(path)

    async def run_login(self, state_path: Path) -> None:
        """Open Avito's homepage in the (headful) browser and wait for the user
        to solve a captcha / log in. Then persist cookies to ``state_path``."""
        if self._context is None:
            raise RuntimeError("AvitoFetcher must be used as an async context manager")
        page = await self._context.new_page()
        try:
            await page.goto(
                _AVITO_ORIGIN, timeout=self._nav_timeout, wait_until="domcontentloaded"
            )
        except PlaywrightError as exc:
            log.warning(
                "не удалось загрузить главную (%s) — реши капчу в открытом окне и нажми Enter",
                exc,
            )
        print(
            "\n=> Браузер открыт. Реши капчу / залогинься, при необходимости открой "
            "поиск с фильтрами, чтобы Авито поверил в человеко-сессию.\n"
            "   Когда страница нормально показывает объявления — вернись сюда "
            "и нажми Enter, чтобы сохранить cookies. Ctrl+C — выйти без сохранения.\n",
            flush=True,
        )
        try:
            await asyncio.to_thread(input)
        except (KeyboardInterrupt, EOFError):
            print("=> Прервано, ничего не сохранил.", flush=True)
            return
        await self.save_storage_state(state_path)
        print(f"=> Сохранил session state в {state_path}", flush=True)

    async def fetch_search(self, url: str) -> list[Item]:
        if self._context is None:
            raise RuntimeError("AvitoFetcher must be used as an async context manager")

        page: Page = await self._context.new_page()
        try:
            try:
                await page.goto(url, timeout=self._nav_timeout, wait_until="domcontentloaded")
            except PlaywrightTimeoutError as exc:
                stub = await _detect_stub(page)
                if stub:
                    raise AvitoFetchError(
                        f"Авито показал страницу-заглушку (captcha / IP ограничен): {stub}"
                    ) from exc
                raise AvitoFetchError(f"navigation timeout: {exc}") from exc
            except PlaywrightError as exc:
                raise AvitoFetchError(f"navigation error: {exc}") from exc

            # Wait for the first item card to appear. If Avito served the sitemap
            # stub or a captcha the selector will never match.
            try:
                await page.wait_for_selector(
                    '[data-marker="item"]', timeout=self._selector_timeout
                )
            except PlaywrightTimeoutError:
                stub = await _detect_stub(page)
                if stub:
                    raise AvitoFetchError(
                        f"Авито показал страницу-заглушку (captcha / IP ограничен): {stub}"
                    )
                raise AvitoParseError(
                    "не нашёл карточки объявлений (data-marker='item') — "
                    "вёрстка изменилась или поиск пустой"
                )

            items = await page.evaluate(_EXTRACT_JS)
        finally:
            await page.close()

        parsed: dict[str, Item] = {}
        for raw in items:
            item = _to_item(raw)
            if item is not None:
                parsed[item.id] = item
        if not parsed:
            raise AvitoParseError("нашёл карточки, но не смог разобрать ни одну")
        return list(parsed.values())


async def _detect_stub(page: Page) -> str | None:
    """Return a short description if the page is Avito's anti-bot stub, else None.

    Runs on a best-effort basis with a small timeout — if reading the page fails
    (e.g. target closed), we swallow the error and return None so the caller can
    fall back to its generic message.
    """
    try:
        title = (await page.title()).strip()
    except PlaywrightError:
        return None
    if any(m in title.lower() for m in _STUB_MARKERS):
        return title or "(без title)"
    try:
        body = await page.evaluate("() => (document.body?.innerText || '').slice(0, 500)")
    except PlaywrightError:
        return None
    if body and any(m in body.lower() for m in _STUB_MARKERS):
        return title or body.splitlines()[0][:120]
    return None


# JS evaluated inside the page to extract items from the DOM after hydration.
# Keeps all the fragile selectors in one place.
_EXTRACT_JS = r"""
() => {
  const out = [];
  const cards = document.querySelectorAll('[data-marker="item"]');
  for (const el of cards) {
    const id = el.getAttribute('data-item-id') || el.id || '';
    const titleEl = el.querySelector('[itemprop="name"], [data-marker="item-title"] h3, h3');
    const title = (titleEl?.textContent || '').trim();
    const linkEl = el.querySelector('a[data-marker="item-title"], a[itemprop="url"], a[href^="/"]');
    const href = linkEl?.getAttribute('href') || '';
    const priceEl = el.querySelector('[itemprop="price"], [data-marker="item-price"] meta[itemprop="price"]');
    let priceAttr = priceEl?.getAttribute('content') || '';
    let priceText = '';
    if (!priceAttr) {
      const priceTextEl = el.querySelector('[data-marker="item-price"], meta[itemprop="price"]');
      priceAttr = priceTextEl?.getAttribute('content') || '';
      priceText = priceTextEl?.textContent || '';
    }
    const imgEl = el.querySelector('img');
    // Avito lazy-loads images: src may be a data: placeholder while srcset has
    // the real CDN URL. Prefer the first http(s) URL we can find anywhere.
    const candidates = [];
    if (imgEl) {
      candidates.push(imgEl.getAttribute('src') || '');
      const ss = imgEl.getAttribute('srcset') || '';
      for (const part of ss.split(',')) candidates.push(part.trim().split(/\s+/)[0] || '');
    }
    let image = '';
    for (const c of candidates) {
      if (c && /^https?:\/\//i.test(c)) { image = c; break; }
    }
    const locEl = el.querySelector('[data-marker="item-address"], [class*="geo-"]');
    const location = (locEl?.textContent || '').trim();
    out.push({ id, title, href, priceAttr, priceText, image, location });
  }
  return out;
}
"""


def _to_item(raw: dict) -> Item | None:
    try:
        item_id = str(raw.get("id") or "").strip()
        title = (raw.get("title") or "").strip()
        href = (raw.get("href") or "").strip()
        if not item_id or not title or not href:
            return None
        url = href if href.startswith("http") else _AVITO_ORIGIN + href
        return Item(
            id=item_id,
            title=title,
            price=_parse_price(raw.get("priceAttr"), raw.get("priceText")),
            url=url,
            image=raw.get("image") or None,
            location=(raw.get("location") or "").strip(),
        )
    except Exception as exc:  # noqa: BLE001 — skip bad card, keep others
        log.debug("skipping card: %s", exc)
        return None


def _parse_price(attr: str | None, text: str | None) -> int | None:
    if attr:
        try:
            v = int(float(attr))
            if v > 0:
                return v
        except ValueError:
            pass
    if text:
        digits = "".join(ch for ch in text if ch.isdigit())
        if digits:
            try:
                v = int(digits)
                if v > 0:
                    return v
            except ValueError:
                pass
    return None


# Back-compat wrapper so other modules can still say `from .fetcher import fetch_search`.
async def fetch_search(url: str) -> list[Item]:
    async with AvitoFetcher() as f:
        return await f.fetch_search(url)
