"""The website backend's link to the bot runner over Redis Streams.

Commands go to the engine's stream `bot-runner:<engine_id>:commands`, one JSON
document per entry in the field `command`. The runner's reports come back on
the stream `bot-runner:status`, field `status`. The bot runner defines both
formats (`bot_runner.engine.commands` and `bot_runner.engine.status`).
"""

import json
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime

from redis.asyncio import Redis
from redis.exceptions import RedisError

_log = logging.getLogger(__name__)

STATUS_KEY = "bot-runner:status"


class BotRunnerUnavailable(RuntimeError):
    """Redis could not be reached, so a command was not sent."""


@dataclass(frozen=True, slots=True)
class Report:
    """One state change the bot runner reported for a bot run."""

    bot_run_id: str
    state: str  # running, stopped or failed
    reason: str | None
    at: datetime


def commands_key(engine_id: str) -> str:
    return f"bot-runner:{engine_id}:commands"


class BotRunnerClient:
    """Send start and stop commands to one engine and read every report."""

    def __init__(
        self,
        redis: Redis,
        *,
        engine_id: str = "default",
        status_key: str = STATUS_KEY,
        block_ms: int = 5000,
    ) -> None:
        self._redis = redis
        self._commands_key = commands_key(engine_id)
        self._status_key = status_key
        self._block_ms = block_ms
        self._last_report_id = "0"  # the oldest report the stream still keeps

    # ---- Commands ----

    async def start(
        self,
        *,
        bot_run_id: str,
        account_id: str,
        strategy_id: str,
        name: str,
        source: str,
        instrument_id: str,
    ) -> None:
        await self._send(
            {
                "type": "start",
                "bot_run_id": bot_run_id,
                "account_id": account_id,
                "instrument_id": instrument_id,
                "strategy": {"id": strategy_id, "name": name, "source": source},
            }
        )

    async def stop(self, *, bot_run_id: str) -> None:
        await self._send({"type": "stop", "bot_run_id": bot_run_id})

    async def _send(self, command: dict) -> None:
        try:
            await self._redis.xadd(self._commands_key, {"command": json.dumps(command)})
        except RedisError as error:
            raise BotRunnerUnavailable(f"Cannot send a bot command: {error}") from None

    # ---- Reports ----

    async def reports(self) -> AsyncIterator[Report]:
        """Yield reports in stream order, forever.

        The first call starts from the oldest report the stream keeps; a call
        after a failure continues after the last report yielded. Malformed
        entries are logged and skipped.
        """
        while True:
            try:
                response = await self._redis.xread(
                    {self._status_key: self._last_report_id}, block=self._block_ms
                )
            except RedisError as error:
                raise BotRunnerUnavailable(
                    f"Cannot read bot reports: {error}"
                ) from None
            for _stream, entries in response:
                for entry_id, fields in entries:
                    self._last_report_id = entry_id
                    report = _parse_report(fields)
                    if report is not None:
                        yield report


def _parse_report(fields: dict[str, str]) -> Report | None:
    try:
        raw = json.loads(fields["status"])
        return Report(
            bot_run_id=str(raw["bot_run_id"]),
            state=str(raw["state"]),
            reason=raw.get("reason"),
            at=datetime.fromisoformat(raw["at"]),
        )
    except (KeyError, TypeError, ValueError) as error:
        _log.warning("skipping a malformed bot report: %r", error)
        return None
