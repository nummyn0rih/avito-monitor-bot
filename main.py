from __future__ import annotations

import argparse
import asyncio
import logging
from pathlib import Path

from avito_monitor.commands import poll_commands
from avito_monitor.config import ConfigError, load
from avito_monitor.fetcher import AvitoFetcher
from avito_monitor.loop import run_forever, run_once
from avito_monitor.notifier import TelegramNotifier
from avito_monitor.state import BotState, RingBufferHandler
from avito_monitor.storage import Storage

ROOT = Path(__file__).resolve().parent
DEFAULT_CONFIG = ROOT / "config.yaml"
DEFAULT_DB = ROOT / "data" / "seen.sqlite"
DEFAULT_STATE = ROOT / "data" / "avito_state.json"


def _parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Avito search monitor bot")
    p.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    p.add_argument("--db", type=Path, default=DEFAULT_DB)
    p.add_argument(
        "--state-file",
        type=Path,
        default=DEFAULT_STATE,
        help="файл с cookies/storage браузерной сессии (создаётся через --login)",
    )
    p.add_argument(
        "--once",
        action="store_true",
        help="сделать один проход и выйти",
    )
    p.add_argument(
        "--seed",
        action="store_true",
        help="пометить текущие объявления как увиденные, ничего не отправлять",
    )
    p.add_argument(
        "--login",
        action="store_true",
        help="открыть headful-браузер, дать решить капчу и сохранить cookies в --state-file",
    )
    p.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
    )
    return p.parse_args()


async def _amain() -> int:
    args = _parse_args()
    log_format = "%(asctime)s %(levelname)s %(name)s: %(message)s"
    logging.basicConfig(level=args.log_level, format=log_format)

    if args.login:
        # Login flow doesn't need Telegram credentials, so we deliberately skip
        # config.load() and just open a browser.
        async with AvitoFetcher(
            headless=False,
            storage_state_path=args.state_file if args.state_file.exists() else None,
        ) as f:
            await f.run_login(args.state_file)
        return 0

    try:
        cfg = load(args.config)
    except ConfigError as exc:
        logging.error("config error: %s", exc)
        return 2

    state = BotState()
    ring = RingBufferHandler(state)
    ring.setLevel(args.log_level)
    ring.setFormatter(logging.Formatter(log_format))
    logging.getLogger().addHandler(ring)

    storage = Storage(args.db)
    notifier = TelegramNotifier(cfg.telegram_bot_token)
    state_path = args.state_file if args.state_file.exists() else None
    try:
        if args.seed or args.once:
            await run_once(
                cfg,
                storage,
                notifier,
                seed_only=args.seed,
                storage_state_path=state_path,
                state=state,
            )
        else:
            fetch_task = asyncio.create_task(
                run_forever(
                    cfg, storage, notifier, storage_state_path=state_path, state=state
                ),
                name="fetch_loop",
            )
            cmd_task = asyncio.create_task(
                poll_commands(cfg, notifier, state), name="command_poller"
            )
            try:
                # If either task exits/raises, cancel the other and surface.
                done, pending = await asyncio.wait(
                    {fetch_task, cmd_task}, return_when=asyncio.FIRST_COMPLETED
                )
                for t in pending:
                    t.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                for t in done:
                    if t.cancelled():
                        continue
                    exc = t.exception()
                    if exc is not None:
                        raise exc
            except (asyncio.CancelledError, KeyboardInterrupt):
                fetch_task.cancel()
                cmd_task.cancel()
                await asyncio.gather(fetch_task, cmd_task, return_exceptions=True)
                raise
    finally:
        await notifier.aclose()
    return 0


def main() -> None:
    try:
        raise SystemExit(asyncio.run(_amain()))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
