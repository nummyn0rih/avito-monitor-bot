from __future__ import annotations

import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterable

from .fetcher import Item


class Storage:
    def __init__(self, db_path: Path) -> None:
        self._path = db_path
        db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as cx:
            cx.execute(
                """
                CREATE TABLE IF NOT EXISTS seen (
                    search_key TEXT NOT NULL,
                    item_id    TEXT NOT NULL,
                    first_seen_at INTEGER NOT NULL,
                    PRIMARY KEY (search_key, item_id)
                )
                """
            )

    @contextmanager
    def _conn(self):
        cx = sqlite3.connect(self._path)
        try:
            yield cx
            cx.commit()
        finally:
            cx.close()

    def known_ids(self, search_key: str) -> set[str]:
        with self._conn() as cx:
            rows = cx.execute(
                "SELECT item_id FROM seen WHERE search_key = ?", (search_key,)
            ).fetchall()
        return {r[0] for r in rows}

    def filter_new(self, search_key: str, items: Iterable[Item]) -> list[Item]:
        known = self.known_ids(search_key)
        return [i for i in items if i.id not in known]

    def mark_seen(self, search_key: str, item_ids: Iterable[str]) -> None:
        now = int(time.time())
        rows = [(search_key, i, now) for i in item_ids]
        if not rows:
            return
        with self._conn() as cx:
            cx.executemany(
                "INSERT OR IGNORE INTO seen(search_key, item_id, first_seen_at) "
                "VALUES (?, ?, ?)",
                rows,
            )

    def count(self, search_key: str) -> int:
        with self._conn() as cx:
            row = cx.execute(
                "SELECT COUNT(*) FROM seen WHERE search_key = ?", (search_key,)
            ).fetchone()
        return int(row[0])
