"""What the engine reports back to the website backend about each bot run.

Entries go to one Redis stream shared by all engines (``bot-runner:status``),
each with one field, ``status``, holding JSON::

    {"bot_run_id": "r1", "state": "running", "reason": null,
     "engine_id": "default", "at": "2026-11-28T10:00:00+00:00"}

- ``running``: the worker loaded the strategy and the session synchronised with
  the exchange and delivered ``on_start``; the bot is trading.
- ``failed``: the bot could not start or its session ended on an error;
  ``reason`` says why. It stays down until the next start command.
- ``stopped``: a stop command, a restart with new settings, or engine shutdown.

The latest entry for a bot run is its current state. After an engine restart,
every bot it starts again reports ``running`` (or ``failed``) anew.
"""

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Protocol

from redis.asyncio import Redis

#: Keep roughly this many entries; status is a log, not the registry.
MAX_ENTRIES = 10_000


class BotState(StrEnum):
    RUNNING = "running"
    FAILED = "failed"
    STOPPED = "stopped"


@dataclass(frozen=True, slots=True)
class BotStatus:
    bot_run_id: str
    state: BotState
    engine_id: str
    reason: str | None = None
    at: datetime | None = None

    def to_json(self) -> str:
        return json.dumps(
            {
                "bot_run_id": self.bot_run_id,
                "state": self.state.value,
                "reason": self.reason,
                "engine_id": self.engine_id,
                "at": (self.at or datetime.now(UTC)).isoformat(),
            }
        )


class StatusSink(Protocol):
    async def publish(self, status: BotStatus) -> None: ...


class RedisStatus:
    def __init__(self, redis: Redis, key: str) -> None:
        self._redis = redis
        self._key = key

    async def publish(self, status: BotStatus) -> None:
        await self._redis.xadd(
            self._key,
            {"status": status.to_json()},
            maxlen=MAX_ENTRIES,
            approximate=True,
        )
