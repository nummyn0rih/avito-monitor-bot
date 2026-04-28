from __future__ import annotations

import logging
import time
from collections import deque
from dataclasses import dataclass, field

from .fetcher import Item


@dataclass
class SearchSnapshot:
    last_pass_at: float | None = None
    last_found: int = 0
    last_new: int = 0
    last_notified: int = 0
    last_error: str | None = None
    last_items: list[Item] = field(default_factory=list)


class BotState:
    """In-process state shared between the fetch loop and the command poller."""

    def __init__(self, *, log_capacity: int = 200) -> None:
        self.started_at: float = time.time()
        self.snapshots: dict[str, SearchSnapshot] = {}
        self.log_buffer: deque[str] = deque(maxlen=log_capacity)

    def _snapshot(self, key: str) -> SearchSnapshot:
        snap = self.snapshots.get(key)
        if snap is None:
            snap = SearchSnapshot()
            self.snapshots[key] = snap
        return snap

    def record_success(
        self, key: str, items: list[Item], new: int, notified: int
    ) -> None:
        snap = self._snapshot(key)
        snap.last_pass_at = time.time()
        snap.last_found = len(items)
        snap.last_new = new
        snap.last_notified = notified
        snap.last_error = None
        snap.last_items = list(items)

    def record_error(self, key: str, exc: BaseException) -> None:
        snap = self._snapshot(key)
        snap.last_pass_at = time.time()
        snap.last_error = f"{type(exc).__name__}: {exc}"


class RingBufferHandler(logging.Handler):
    """Logging handler that mirrors records into a BotState's log_buffer."""

    def __init__(self, state: BotState) -> None:
        super().__init__()
        self._state = state

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._state.log_buffer.append(self.format(record))
        except Exception:  # noqa: BLE001 — never let logging crash the bot
            self.handleError(record)
