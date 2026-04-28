from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path

import yaml
from dotenv import load_dotenv


@dataclass(frozen=True)
class SearchConfig:
    name: str
    url: str
    chat_id: str
    key: str


@dataclass(frozen=True)
class AppConfig:
    telegram_bot_token: str
    poll_interval_seconds: int
    jitter_seconds: int
    searches: list[SearchConfig]
    # The chat allowed to issue bot commands. Empty if user only wired chat_id
    # per-search and never set a default — in that case the command poller stays
    # off (would have nobody trusted to talk to).
    default_chat_id: str = ""


class ConfigError(Exception):
    pass


def _search_key(url: str) -> str:
    return hashlib.md5(url.encode("utf-8")).hexdigest()[:12]


def load(config_path: Path, env_path: Path | None = None) -> AppConfig:
    load_dotenv(env_path) if env_path else load_dotenv()

    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    default_chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token:
        raise ConfigError("TELEGRAM_BOT_TOKEN is not set (see .env.example)")

    if not config_path.exists():
        raise ConfigError(f"Config file not found: {config_path}")

    raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    poll = int(raw.get("poll_interval_seconds", 180))
    jitter = int(raw.get("jitter_seconds", 60))
    raw_searches = raw.get("searches") or []
    if not raw_searches:
        raise ConfigError("config.yaml: no searches defined")

    searches: list[SearchConfig] = []
    for i, item in enumerate(raw_searches):
        name = (item.get("name") or f"search-{i+1}").strip()
        url = (item.get("url") or "").strip()
        if not url:
            raise ConfigError(f"search '{name}': url is required")
        chat_id = str(item.get("chat_id") or "").strip() or default_chat
        if not chat_id:
            raise ConfigError(
                f"search '{name}': no chat_id and TELEGRAM_CHAT_ID is empty"
            )
        searches.append(
            SearchConfig(name=name, url=url, chat_id=chat_id, key=_search_key(url))
        )

    return AppConfig(
        telegram_bot_token=token,
        poll_interval_seconds=poll,
        jitter_seconds=jitter,
        searches=searches,
        default_chat_id=default_chat,
    )
