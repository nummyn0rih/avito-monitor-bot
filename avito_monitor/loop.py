from __future__ import annotations

import asyncio
import logging
import random
from dataclasses import dataclass
from pathlib import Path

from .config import AppConfig, SearchConfig
from .fetcher import AvitoFetcher, AvitoFetchError, AvitoParseError, Item
from .notifier import TelegramNotifier
from .state import BotState
from .storage import Storage

log = logging.getLogger(__name__)

# Cap messages per pass per search so that if Avito ever returns a surprise
# backlog we don't flood the chat.
_MAX_NOTIFICATIONS_PER_PASS = 10
# Tiny breather between searches in the same pass to avoid hammering Avito.
_INTER_SEARCH_DELAY_SECONDS = 3


@dataclass
class PassResult:
    found: int
    new: int
    notified: int


async def run_once(
    cfg: AppConfig,
    storage: Storage,
    notifier: TelegramNotifier,
    *,
    seed_only: bool = False,
    storage_state_path: Path | None = None,
    state: BotState | None = None,
) -> None:
    async with AvitoFetcher(storage_state_path=storage_state_path) as fetcher:
        for idx, search in enumerate(cfg.searches):
            if idx > 0:
                await asyncio.sleep(_INTER_SEARCH_DELAY_SECONDS)
            try:
                result, items = await _process_search(
                    fetcher, search, storage, notifier, seed_only=seed_only
                )
            except AvitoFetchError as exc:
                log.warning('search="%s" fetch error: %s', search.name, exc)
                if state is not None:
                    state.record_error(search.key, exc)
                continue
            except AvitoParseError as exc:
                log.warning('search="%s" parse error: %s', search.name, exc)
                if state is not None:
                    state.record_error(search.key, exc)
                continue
            except Exception as exc:  # noqa: BLE001
                log.exception('search="%s" unexpected error', search.name)
                if state is not None:
                    state.record_error(search.key, exc)
                continue
            log.info(
                'search="%s" found=%d new=%d notified=%d',
                search.name,
                result.found,
                result.new,
                result.notified,
            )
            if state is not None:
                state.record_success(search.key, items, result.new, result.notified)


async def run_forever(
    cfg: AppConfig,
    storage: Storage,
    notifier: TelegramNotifier,
    *,
    storage_state_path: Path | None = None,
    state: BotState | None = None,
) -> None:
    while True:
        await run_once(
            cfg,
            storage,
            notifier,
            storage_state_path=storage_state_path,
            state=state,
        )
        delay = max(
            10,
            cfg.poll_interval_seconds
            + random.uniform(-cfg.jitter_seconds, cfg.jitter_seconds),
        )
        log.debug("sleeping %.1fs", delay)
        await asyncio.sleep(delay)


async def _process_search(
    fetcher: AvitoFetcher,
    search: SearchConfig,
    storage: Storage,
    notifier: TelegramNotifier,
    *,
    seed_only: bool,
) -> tuple[PassResult, list[Item]]:
    items: list[Item] = await fetcher.fetch_search(search.url)
    known_before = storage.count(search.key)
    new_items = storage.filter_new(search.key, items)

    first_run = known_before == 0
    notified = 0
    if new_items and not first_run and not seed_only:
        # Freshest ads last so the chat reads naturally top-to-bottom.
        new_items.sort(key=lambda i: i.id)
        for item in new_items[:_MAX_NOTIFICATIONS_PER_PASS]:
            if await notifier.send_item(search.chat_id, search.name, item):
                notified += 1

    storage.mark_seen(search.key, (i.id for i in items))
    return PassResult(found=len(items), new=len(new_items), notified=notified), items
