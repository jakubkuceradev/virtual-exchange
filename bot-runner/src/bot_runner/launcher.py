"""Start a fleet of bots from a file: ``bot-runner launch FLEET``.

Meant to run once whenever the application starts. The fleet file (TOML) names
an engine and lists bots::

    engine_id = "operators"
    instrument_id = "QCX-EUR"                 # every bot's market, unless it names one

    [[bots]]
    name = "mm-01"                            # the bot run ID is "fleet:mm-01"
    account_id = "mm-01"
    strategy = "strategies/market_maker.py"   # relative to the fleet file
    params = { half_spread_bps = 5 }
    action_latency_ms = [10, 60]              # optional; else the engine's

For each bot it writes a start command to the engine's stream, with the
strategy's source and the bot's parameters appended as ``PARAMS = {...}``.
The engine ignores a start identical to the one it runs, so launching again
changes only bots whose file or parameters changed. Fleet bots started before
that are no longer in the file are stopped.
"""

import json
import logging
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from redis.asyncio import Redis

from bot_runner.engine.commands import InvalidCommand, StartBot, parse_command

RUN_ID_PREFIX = "fleet:"
logger = logging.getLogger("bot_runner.launcher")


class FleetError(ValueError):
    """The fleet file is missing, malformed or inconsistent."""


@dataclass(frozen=True, slots=True)
class FleetBot:
    name: str
    account_id: str
    strategy: Path
    params: dict[str, Any] = field(default_factory=dict)
    instrument_id: str | None = None  # None: the engine's first listed instrument
    #: [min, max] milliseconds instead of the engine's ACTION_LATENCY.
    action_latency_ms: list[float] | None = None

    @property
    def run_id(self) -> str:
        return RUN_ID_PREFIX + self.name

    def source(self) -> str:
        """The strategy file with this bot's parameters appended."""
        text = self.strategy.read_text(encoding="utf-8")
        return (
            f"{text.rstrip()}\n\n"
            f"# Set by the launcher for {self.name}.\n"
            f"PARAMS = {self.params!r}\n"
        )

    def start_command(self) -> dict[str, Any]:
        command: dict[str, Any] = {
            "type": "start",
            "bot_run_id": self.run_id,
            "account_id": self.account_id,
            "strategy": {
                "id": self.strategy.stem,
                "name": self.name,
                "source": self.source(),
            },
        }
        if self.instrument_id:
            command["instrument_id"] = self.instrument_id
        if self.action_latency_ms is not None:
            command["action_latency_ms"] = list(self.action_latency_ms)
        return command


@dataclass(frozen=True, slots=True)
class Fleet:
    engine_id: str
    bots: tuple[FleetBot, ...]

    @property
    def stream_key(self) -> str:
        return f"bot-runner:{self.engine_id}:commands"


def load_fleet(path: Path) -> Fleet:
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise FleetError(f"cannot read {path}: {error}") from None
    engine_id = raw.get("engine_id")
    if not isinstance(engine_id, str) or not engine_id:
        raise FleetError("engine_id must be a non-empty string")
    bots, names, accounts = [], set(), set()
    for entry in raw.get("bots", []):
        try:
            bot = FleetBot(
                name=str(entry["name"]),
                account_id=str(entry["account_id"]),
                strategy=(path.parent / entry["strategy"]).resolve(),
                params=dict(entry.get("params", {})),
                instrument_id=entry.get("instrument_id", raw.get("instrument_id")),
                action_latency_ms=entry.get("action_latency_ms"),
            )
        except (KeyError, TypeError) as error:
            raise FleetError(f"bot entry {entry!r} is missing {error}") from None
        if bot.name in names:
            raise FleetError(f"bot name {bot.name!r} is used twice")
        if bot.account_id in accounts:
            # A bot treats every order on its account as its own.
            raise FleetError(f"account {bot.account_id!r} has two bots")
        if not bot.strategy.is_file():
            raise FleetError(f"{bot.name}: no strategy file {bot.strategy}")
        names.add(bot.name)
        accounts.add(bot.account_id)
        bots.append(bot)
    return Fleet(engine_id, tuple(bots))


async def running_fleet_bots(redis: Redis, key: str) -> set[str]:
    """Run IDs of fleet bots whose latest command on ``key`` is a start."""
    latest: dict[str, bool] = {}
    start = "-"
    while entries := await redis.xrange(key, min=start, count=500):
        for _entry_id, fields in entries:
            try:
                command = parse_command({_text(k): _text(v) for k, v in fields.items()})
            except InvalidCommand:
                continue
            if command.bot_run_id.startswith(RUN_ID_PREFIX):
                latest[command.bot_run_id] = isinstance(command, StartBot)
        start = "(" + _text(entries[-1][0])  # after the last entry read
    return {run_id for run_id, started in latest.items() if started}


async def launch(redis: Redis, fleet: Fleet) -> tuple[int, int]:
    """Start every bot in ``fleet``, stop fleet bots no longer in it."""
    running = await running_fleet_bots(redis, fleet.stream_key)
    for bot in fleet.bots:
        command = bot.start_command()
        await redis.xadd(fleet.stream_key, {"command": json.dumps(command)})
    stale = running - {bot.run_id for bot in fleet.bots}
    for run_id in sorted(stale):
        stop = {"type": "stop", "bot_run_id": run_id}
        await redis.xadd(fleet.stream_key, {"command": json.dumps(stop)})
    logger.info(
        "launched %d bots on engine %s; stopped %d no longer in the fleet",
        len(fleet.bots),
        fleet.engine_id,
        len(stale),
    )
    return len(fleet.bots), len(stale)


def redis_from_env() -> Redis:
    """REDIS_URL naming the ACL user, and optional REDIS_PASSWORD_FILE."""
    url = os.environ.get("REDIS_URL")
    if not url:
        raise FleetError("REDIS_URL is not set")
    password = None
    if password_file := os.environ.get("REDIS_PASSWORD_FILE"):
        password = Path(password_file).read_text(encoding="utf-8").strip()
        if not password:
            raise FleetError("REDIS_PASSWORD_FILE is empty")
    return Redis.from_url(url, password=password)


def _text(value: str | bytes) -> str:
    return value.decode() if isinstance(value, bytes) else value
