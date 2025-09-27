"""Command-line interface for the Hibachi delta-neutral trading bot."""
from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path
from typing import Optional

from hibachi_bot.config import BotConfig, load_config, write_example_config
from hibachi_bot.trading import TradingBot

_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def configure_logging(level: str) -> None:
    logging.basicConfig(level=level.upper(), format=_LOG_FORMAT, datefmt="%Y-%m-%d %H:%M:%S")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Hibachi delta-neutral trading bot")
    parser.add_argument(
        "--config",
        default="config.json",
        help="Path to bot configuration file (default: config.json)",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        help="Logging level (DEBUG, INFO, WARNING, ERROR)",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    start_parser = subparsers.add_parser("start", help="Start delta-neutral trading")
    start_parser.add_argument(
        "--max-cycles",
        type=int,
        default=None,
        help="Maximum number of trading cycles to run (default: unlimited)",
    )

    subparsers.add_parser("overview", help="Show balances and open positions for all accounts")
    subparsers.add_parser("close", help="Close all open positions on all accounts")

    example_parser = subparsers.add_parser("write-example", help="Write example configuration file")
    example_parser.add_argument(
        "--output",
        default="example_config.json",
        help="Destination path for example configuration",
    )

    return parser


def load_bot(config_path: str | Path) -> TradingBot:
    cfg = load_config(config_path)
    return TradingBot(cfg)


def cmd_start(bot: TradingBot, max_cycles: Optional[int]) -> None:
    bot.start_trading(max_cycles=max_cycles)


def cmd_overview(bot: TradingBot) -> None:
    overview = bot.accounts_overview()
    print(json.dumps(overview, indent=2))


def cmd_close(bot: TradingBot) -> None:
    bot.close_all_positions()


def cmd_write_example(path: str | Path) -> None:
    write_example_config(path)
    print(f"Wrote example configuration to {path}")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    configure_logging(args.log_level)

    if args.command == "write-example":
        cmd_write_example(args.output)
        return 0

    bot = load_bot(args.config)

    if args.command == "start":
        cmd_start(bot, args.max_cycles)
    elif args.command == "overview":
        cmd_overview(bot)
    elif args.command == "close":
        cmd_close(bot)
    else:  # pragma: no cover - argparse prevents
        parser.error(f"Unknown command {args.command}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

