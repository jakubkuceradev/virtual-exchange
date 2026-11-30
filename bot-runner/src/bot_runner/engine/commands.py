"""Lifecycle commands the website backend sends an engine.

Each Redis stream entry has one field, ``command``, holding JSON::

    {"type": "start", "bot_run_id": "r1", "account_id": "a1",
     "instrument_id": "ABC-USD",            # optional
     "action_latency_ms": [10, 60],         # optional; overrides the engine's
     "strategy": {"id": "s1", "name": "Market maker", "source": "<.py text>"}}

    {"type": "stop", "bot_run_id": "r1"}

The stream's order is the command order: the latest entry for a bot run wins,
so duplicate and out-of-order commands need no extra versioning.
"""

import json
from dataclasses import dataclass, field
from typing import Any


class InvalidCommand(Exception):
    """A stream entry that is not a well-formed command; it is skipped."""


@dataclass(frozen=True, slots=True)
class StrategySource:
    strategy_id: str
    name: str
    source: str = field(repr=False)  # the .py file's text; runs only in a worker


@dataclass(frozen=True, slots=True)
class StartBot:
    bot_run_id: str
    account_id: str
    strategy: StrategySource
    instrument_id: str | None = None
    #: Milliseconds (min, max); None takes the engine's ``ACTION_LATENCY``.
    action_latency_ms: tuple[float, float] | None = None

    @property
    def action_latency(self) -> tuple[float, float] | None:
        """The override in seconds, or None."""
        if self.action_latency_ms is None:
            return None
        low, high = self.action_latency_ms
        return low / 1000, high / 1000


@dataclass(frozen=True, slots=True)
class StopBot:
    bot_run_id: str


type Command = StartBot | StopBot


def parse_command(fields: dict[str, str]) -> Command:
    try:
        raw = json.loads(fields["command"])
        kind = raw["type"]
        run_id = _text(raw, "bot_run_id")
        if kind == "stop":
            return StopBot(run_id)
        if kind == "start":
            strategy = raw["strategy"]
            instrument = raw.get("instrument_id")
            if instrument is not None and not isinstance(instrument, str):
                raise TypeError("instrument_id must be a string")
            return StartBot(
                bot_run_id=run_id,
                account_id=_text(raw, "account_id"),
                strategy=StrategySource(
                    _text(strategy, "id"),
                    _text(strategy, "name"),
                    _text(strategy, "source"),
                ),
                instrument_id=instrument,
                action_latency_ms=_latency(raw.get("action_latency_ms")),
            )
    except (ValueError, KeyError, TypeError) as error:
        raise InvalidCommand(f"malformed command: {error!r}") from None
    raise InvalidCommand(f"unknown command type {kind!r}")


def _text(raw: dict[str, Any], key: str) -> str:
    value = raw[key]
    if not isinstance(value, str) or not value:
        raise TypeError(f"{key} must be a non-empty string")
    return value


def _latency(value: Any) -> tuple[float, float] | None:
    if value is None:
        return None
    if not isinstance(value, list) or len(value) != 2:
        raise TypeError("action_latency_ms must be [min, max]")
    if not all(isinstance(v, int | float) and not isinstance(v, bool) for v in value):
        raise TypeError("action_latency_ms must hold numbers")
    low, high = float(value[0]), float(value[1])
    if not 0 <= low <= high:
        raise ValueError("action_latency_ms needs 0 <= min <= max")
    return low, high
