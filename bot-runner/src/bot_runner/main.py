"""Command line.

``bot-runner run package.module:StrategyClass`` runs one strategy as a single
session, in this process (for debugging) or with ``--subprocess`` in a worker
process as the engine would. Settings: EXCHANGE_URL, BOT_TOKEN or
BOT_TOKEN_FILE, optional INSTRUMENT_ID.

``bot-runner engine`` runs one session per bot, each strategy in its own worker
process, as the website backend commands through Redis. Settings: EXCHANGE_URL, REDIS_URL, BOT_TOKENS_DIR (one token file
per account ID until bot session grants exist), optional ENGINE_ID and
CALLBACK_TIMEOUT.

``bot-runner launch FLEET`` starts the bots listed in a fleet file once and
exits (see ``bot_runner.launcher``). Settings: REDIS_URL, REDIS_PASSWORD_FILE.

All read LOG_LEVEL.
"""

import argparse
import asyncio
import importlib
import importlib.util
import logging
import os
import sys
from pathlib import Path

from redis.asyncio import Redis

from bot_runner.engine.command_source import RedisCommands
from bot_runner.engine.config import EngineConfig
from bot_runner.engine.engine import Engine
from bot_runner.engine.market_source import RedisMarketData
from bot_runner.engine.status import RedisStatus
from bot_runner.host.base import HostError
from bot_runner.host.inprocess import InProcessHost
from bot_runner.host.loader import StrategyError
from bot_runner.host.subprocess_host import SubprocessHost
from bot_runner.launcher import launch, load_fleet, redis_from_env
from bot_runner.session.config import SessionConfig
from bot_runner.session.credentials import CredentialError, StaticToken
from bot_runner.session.session import FatalError, Session, install_stop_signals
from bot_runner.strategy.abc_strategy import BaseStrategy
from bot_runner.transport.stream import StreamRejected


def load(spec: str) -> type[BaseStrategy]:
    module_name, _, class_name = spec.partition(":")
    if not module_name or not class_name:
        raise SystemExit(f"expected module:Class, got {spec!r}")
    strategy = getattr(importlib.import_module(module_name), class_name, None)
    if not (isinstance(strategy, type) and issubclass(strategy, BaseStrategy)):
        raise SystemExit(f"{spec} is not a BaseStrategy subclass")
    return strategy


def run_session(args: argparse.Namespace) -> None:
    sys.path.insert(0, os.path.abspath(args.path))
    config, token = SessionConfig.from_env(), StaticToken.from_env()
    if not args.subprocess:
        strategy = load(args.strategy)()
        Session(InProcessHost(strategy), config, token).run()
        return
    # As the engine runs it: only the file's text reaches a worker process.
    module_name, _, class_name = args.strategy.partition(":")
    spec = importlib.util.find_spec(module_name)
    if spec is None or not spec.origin or not class_name:
        raise SystemExit(f"cannot find the source of {args.strategy}")
    source = Path(spec.origin).read_text(encoding="utf-8")

    async def run() -> None:
        host = SubprocessHost("run", call_timeout=args.callback_timeout)
        await host.start(source, class_name)
        try:
            session = Session(host, config, token)
            install_stop_signals(session.stop)
            await session.run_async()
        finally:
            await host.close()

    asyncio.run(run())


def run_launcher(args: argparse.Namespace) -> None:
    fleet = load_fleet(Path(args.fleet))

    async def run() -> None:
        redis = redis_from_env()
        try:
            await launch(redis, fleet)
        finally:
            await redis.aclose()

    asyncio.run(run())


def run_engine(args: argparse.Namespace) -> None:
    config = EngineConfig.from_env()
    redis = Redis.from_url(config.redis_url, password=config.redis_password())
    market_data = None
    if config.market_book_key and config.market_trades_key:
        market_data = RedisMarketData(
            redis, config.market_book_key, config.market_trades_key
        )
    Engine(
        config,
        RedisCommands(redis, config.stream_key),
        status=RedisStatus(redis, config.status_key),
        market_data=market_data,
    ).run()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="bot-runner", description=__doc__)
    parser.add_argument("--log-level", default=os.environ.get("LOG_LEVEL", "INFO"))
    commands = parser.add_subparsers(dest="command", required=True)
    single = commands.add_parser("run", help="run one strategy as a single session")
    single.add_argument("strategy", help="module:Class of a BaseStrategy subclass")
    single.add_argument(
        "--path", default=".", help="directory to import the strategy from"
    )
    single.add_argument(
        "--subprocess",
        action="store_true",
        help="run the strategy in a worker process, exactly as the engine does",
    )
    single.add_argument(
        "--callback-timeout",
        type=float,
        default=1.0,
        help="seconds a callback may take with --subprocess",
    )
    single.set_defaults(handler=run_session)
    engine = commands.add_parser("engine", help="run bots as the backend commands")
    engine.set_defaults(handler=run_engine)
    launcher = commands.add_parser(
        "launch", help="start the bots of a fleet file once, then exit"
    )
    launcher.add_argument("fleet", help="fleet file (TOML), e.g. fleet/operators.toml")
    launcher.set_defaults(handler=run_launcher)
    args = parser.parse_args(argv)

    level = logging.getLevelName(args.log_level.upper())
    logging.basicConfig(
        level=level, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    if level != logging.DEBUG:
        logging.getLogger("httpx2").setLevel(logging.WARNING)  # one line per request
    try:
        args.handler(args)
    except (
        StreamRejected,
        FatalError,
        CredentialError,
        StrategyError,
        HostError,
        ValueError,
    ) as error:
        raise SystemExit(f"bot-runner: {error}") from None


if __name__ == "__main__":
    main()
