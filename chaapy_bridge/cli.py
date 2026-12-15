"""Command line entry point: ``chaapy-bridge -c config.toml``."""
from __future__ import annotations

import argparse
import asyncio
import logging
from typing import List, Optional

from chaapar import AsyncBot
from chaapar.exceptions import ChaaparError

from . import __version__
from .bridge import Bridge
from .config import Config, ConfigError, load_config
from .store import Store
from .telegram import TelegramClient, TelegramError, TelegramNetworkError

logger = logging.getLogger("chaapy_bridge")


async def run(config: Config) -> None:
    store = Store(config.database)
    telegram = TelegramClient(config.telegram_token, api_url=config.telegram_api_url, proxy=config.telegram_proxy)
    chaapar = AsyncBot(config.chaapar_token, api_url=config.chaapar_api_url)
    try:
        await Bridge(config, telegram, chaapar, store).run()
    finally:
        await telegram.close()
        await chaapar.close()
        store.close()


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="chaapy-bridge",
                                     description="Mirror Telegram <-> Chaapar channels and groups.")
    parser.add_argument("-c", "--config", help="TOML config file (default: $BRIDGE_CONFIG or config.toml)")
    parser.add_argument("--env-file", default=".env", help="file with TELEGRAM_TOKEN / CHAAPAR_TOKEN (default .env)")
    parser.add_argument("--check", action="store_true", help="validate the config, print the pairs and exit")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config, env_file=args.env_file)
    except ConfigError as e:
        parser.exit(2, f"config error: {e}\n")
    logging.basicConfig(level=getattr(logging, config.log_level, logging.INFO),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if args.check:
        for pair in config.pairs:
            print(f"{pair.name}: {pair.kind} telegram={pair.telegram_chat_id} "
                  f"chaapar={pair.chaapar_chat_id} direction={pair.direction}")
        return 0
    try:
        asyncio.run(run(config))
    except KeyboardInterrupt:  # pragma: no cover
        pass
    except (TelegramError, TelegramNetworkError, ChaaparError) as e:
        logger.error("Bridge stopped: %s", e)
        return 1
    return 0
