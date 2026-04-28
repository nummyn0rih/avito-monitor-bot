from __future__ import annotations

import asyncio
import html
import logging
import time
from typing import Any

import httpx

from .config import AppConfig
from .fetcher import Item
from .notifier import TelegramNotifier
from .state import BotState, SearchSnapshot

log = logging.getLogger(__name__)

_LONG_POLL_TIMEOUT_S = 30
_HTTP_TIMEOUT_S = 35
_BACKOFF_AFTER_ERROR_S = 5

_LAST_DEFAULT = 5
_LAST_MAX = 20
_LOG_DEFAULT = 30
_LOG_MAX = 150

_HELP = (
    "<b>Команды:</b>\n"
    "/status — последний проход по каждому поиску\n"
    f"/last [N] — последние N объявлений из кэша (по умолчанию {_LAST_DEFAULT}, макс {_LAST_MAX})\n"
    f"/log [N] — последние N строк лога (по умолчанию {_LOG_DEFAULT}, макс {_LOG_MAX})\n"
    "/help — эта справка"
)

_BOT_COMMANDS_FOR_MENU = [
    {"command": "status", "description": "последний проход бота"},
    {"command": "last", "description": "последние объявления из кэша"},
    {"command": "log", "description": "хвост лога"},
    {"command": "help", "description": "список команд"},
]


async def poll_commands(
    cfg: AppConfig,
    notifier: TelegramNotifier,
    state: BotState,
) -> None:
    """Long-poll Telegram getUpdates and dispatch bot commands.

    Replies only to messages from cfg.default_chat_id; other senders are
    logged and ignored. Cancels cleanly on asyncio.CancelledError.
    """
    if not cfg.default_chat_id:
        log.warning(
            "TELEGRAM_CHAT_ID не задан — поллинг команд отключён "
            "(некому отвечать без авторизации)"
        )
        return

    await _register_commands_menu(cfg, notifier)

    offset = 0
    # First poll: drain backlog without acting on it (offset=-1 returns the last
    # update only, which lets us sync the offset cursor cheaply).
    initial = await _api(notifier, "getUpdates", {"timeout": 0, "offset": -1})
    if initial:
        results = initial.get("result") or []
        if results:
            offset = max(u.get("update_id", 0) for u in results) + 1
            log.info("commands: skipped %d historical update(s), offset=%d",
                     len(results), offset)

    log.info("commands: ready (chat_id=%s)", cfg.default_chat_id)
    while True:
        try:
            resp = await _api(
                notifier,
                "getUpdates",
                {"timeout": _LONG_POLL_TIMEOUT_S, "offset": offset},
                request_timeout=_HTTP_TIMEOUT_S,
            )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("commands: getUpdates failed, sleeping %ds", _BACKOFF_AFTER_ERROR_S)
            await asyncio.sleep(_BACKOFF_AFTER_ERROR_S)
            continue

        if not resp or not resp.get("ok"):
            await asyncio.sleep(_BACKOFF_AFTER_ERROR_S)
            continue

        for update in resp.get("result") or []:
            offset = max(offset, update.get("update_id", 0) + 1)
            try:
                await _handle_update(cfg, notifier, state, update)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("commands: handler crashed on update %s",
                              update.get("update_id"))


async def _register_commands_menu(cfg: AppConfig, notifier: TelegramNotifier) -> None:
    # Default-scope commands — pick up by anyone who privately messages the bot.
    res = await _api(notifier, "setMyCommands", {"commands": _BOT_COMMANDS_FOR_MENU})
    ok = bool(res and res.get("ok"))

    # Chat-scoped re-registration forces the user's client to refresh its cache —
    # without this Telegram Desktop sometimes keeps showing a stale (empty) list.
    chat_id_int: int | None = None
    try:
        chat_id_int = int(cfg.default_chat_id)
    except ValueError:
        pass
    if chat_id_int is not None:
        await _api(
            notifier,
            "setMyCommands",
            {
                "scope": {"type": "chat", "chat_id": chat_id_int},
                "commands": _BOT_COMMANDS_FOR_MENU,
            },
        )
        # Force the blue "Menu" button to expand the command list (vs the
        # default which lets Telegram decide and often stays hidden).
        await _api(
            notifier,
            "setChatMenuButton",
            {"chat_id": chat_id_int, "menu_button": {"type": "commands"}},
        )

    if ok:
        log.info("commands: menu registered")
    else:
        log.warning("commands: setMyCommands failed (continuing): %s", res)


async def _handle_update(
    cfg: AppConfig,
    notifier: TelegramNotifier,
    state: BotState,
    update: dict[str, Any],
) -> None:
    msg = update.get("message") or update.get("edited_message")
    if not msg:
        return
    text: str = (msg.get("text") or "").strip()
    if not text.startswith("/"):
        return
    chat = msg.get("chat") or {}
    chat_id = str(chat.get("id") or "")
    if chat_id != cfg.default_chat_id:
        log.info("commands: ignoring message from foreign chat_id=%s", chat_id)
        return

    cmd, arg = _parse_command(text)
    log.info("commands: %s arg=%s", cmd, arg)

    if cmd in ("/start", "/help"):
        await _reply(notifier, chat_id, _HELP)
    elif cmd == "/status":
        await _reply(notifier, chat_id, _render_status(cfg, state))
    elif cmd == "/log":
        n = _clamp(arg, _LOG_DEFAULT, 1, _LOG_MAX)
        await _reply(notifier, chat_id, _render_log(state, n))
    elif cmd == "/last":
        n = _clamp(arg, _LAST_DEFAULT, 1, _LAST_MAX)
        await _reply(notifier, chat_id, _render_last(cfg, state, n))
    else:
        await _reply(notifier, chat_id, "Не знаю такой команды. /help — список.")


def _parse_command(text: str) -> tuple[str, int | None]:
    """Split '/cmd@bot 5' into ('/cmd', 5). Returns (cmd_lower, optional int)."""
    parts = text.split()
    head = parts[0]
    # /cmd@botname → /cmd
    if "@" in head:
        head = head.split("@", 1)[0]
    cmd = head.lower()
    arg: int | None = None
    if len(parts) > 1:
        try:
            arg = int(parts[1])
        except ValueError:
            arg = None
    return cmd, arg


def _clamp(value: int | None, default: int, lo: int, hi: int) -> int:
    if value is None:
        return default
    return max(lo, min(hi, value))


def _render_status(cfg: AppConfig, state: BotState) -> str:
    uptime = _human_delta(time.time() - state.started_at)
    lines = [f"<b>avito-monitor</b> · uptime {uptime}"]
    for search in cfg.searches:
        snap = state.snapshots.get(search.key)
        name = html.escape(search.name)
        if snap is None or snap.last_pass_at is None:
            lines.append(f"\n🔎 <b>{name}</b>\n• ещё не было прохода")
            continue
        ago = _human_delta(time.time() - snap.last_pass_at) + " назад"
        if snap.last_error:
            err = html.escape(snap.last_error)
            lines.append(
                f"\n🔎 <b>{name}</b>\n"
                f"• последний проход: {ago}\n"
                f"• ⚠️ ошибка: <code>{err}</code>"
            )
        else:
            lines.append(
                f"\n🔎 <b>{name}</b>\n"
                f"• последний проход: {ago}\n"
                f"• found={snap.last_found} new={snap.last_new} notified={snap.last_notified}"
            )
    return "\n".join(lines)


def _render_log(state: BotState, n: int) -> str:
    if not state.log_buffer:
        return "Лог пуст."
    tail = list(state.log_buffer)[-n:]
    body = html.escape("\n".join(tail))
    return f"<pre>{body}</pre>"


def _render_last(cfg: AppConfig, state: BotState, n: int) -> str:
    # MVP: show items from the first configured search. With multiple searches
    # we'd want /last <searchname> N, but until that's needed keep it simple.
    if not cfg.searches:
        return "Нет настроенных поисков."
    search = cfg.searches[0]
    snap: SearchSnapshot | None = state.snapshots.get(search.key)
    if snap is None or not snap.last_items:
        return "Кэш пуст — подожди первый проход."
    items = snap.last_items[:n]
    lines = [f"<b>{html.escape(search.name)}</b> · последние {len(items)}"]
    for i, item in enumerate(items, start=1):
        lines.append(_compact_item_line(i, item))
    return "\n".join(lines)


def _compact_item_line(i: int, item: Item) -> str:
    title = html.escape(item.title)
    parts = [f'{i}. <a href="{item.url}">{title}</a>']
    if item.price:
        price = f"{item.price:,} ₽".replace(",", " ")
        parts.append(price)
    if item.location:
        parts.append(html.escape(item.location))
    return " · ".join(parts)


def _human_delta(seconds: float) -> str:
    s = int(seconds)
    if s < 60:
        return f"{s}с"
    if s < 3600:
        return f"{s // 60}м"
    if s < 86400:
        h, m = divmod(s // 60, 60)
        return f"{h}ч {m}м"
    d, rem = divmod(s, 86400)
    h = rem // 3600
    return f"{d}д {h}ч"


async def _reply(notifier: TelegramNotifier, chat_id: str, text: str) -> None:
    # Telegram caps messages at 4096 chars; we trim defensively to avoid 400s.
    if len(text) > 4000:
        text = text[:4000] + "\n…(обрезано)"
    await notifier.send_text(chat_id, text)


async def _api(
    notifier: TelegramNotifier,
    method: str,
    payload: dict[str, Any],
    *,
    request_timeout: float | None = None,
) -> dict[str, Any] | None:
    """Direct call to Bot API that returns the parsed JSON body (vs the bool
    used by user-facing notifications). Reuses notifier's httpx client."""
    url = f"https://api.telegram.org/bot{notifier._token}/{method}"
    try:
        if request_timeout is not None:
            resp = await notifier._client.post(url, json=payload, timeout=request_timeout)
        else:
            resp = await notifier._client.post(url, json=payload)
    except httpx.HTTPError as exc:
        log.warning("commands: %s network error: %s", method, exc)
        return None
    if resp.status_code != 200:
        log.warning(
            "commands: %s failed: HTTP %s, body=%s",
            method,
            resp.status_code,
            resp.text[:300],
        )
        return None
    try:
        return resp.json()
    except ValueError:
        log.warning("commands: %s returned non-JSON body", method)
        return None
