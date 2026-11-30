"""Where an engine's lifecycle commands come from.

``RedisCommands`` reads one Redis stream per engine without a consumer group:
on start it reads the whole stream (the backlog) so the engine can rebuild the
set of bots that should run, then follows new entries. Nothing is acknowledged
or deleted; the stream itself is the record of what the backend asked for.
"""

import logging
from collections.abc import AsyncIterator
from typing import Protocol

from redis.asyncio import Redis

from bot_runner.engine.commands import Command, InvalidCommand, parse_command

BATCH = 100


class CommandSource(Protocol):
    async def backlog(self) -> list[Command]:
        """Every command so far, oldest first."""
        ...

    def follow(self) -> AsyncIterator[Command]:
        """Commands after the backlog, as they arrive; resumes after errors."""
        ...


class RedisCommands:
    def __init__(self, redis: Redis, key: str, block_ms: int = 5000) -> None:
        self._redis = redis
        self._key = key
        self._block_ms = block_ms
        self._last_id = "0"  # the last entry read; following resumes after it
        self.logger = logging.getLogger("bot_runner.engine.commands")

    async def backlog(self) -> list[Command]:
        commands: list[Command] = []
        cursor = "0"
        while True:
            batch, cursor, raw_count = await self._read_batch(cursor, block_ms=None)
            commands.extend(batch)
            if raw_count == 0:
                break
        self._last_id = cursor
        return commands

    async def follow(self) -> AsyncIterator[Command]:
        while True:
            commands, self._last_id, _ = await self._read_batch(
                self._last_id, block_ms=self._block_ms
            )
            for command in commands:
                yield command

    async def _read_batch(
        self, cursor: str, block_ms: int | None
    ) -> tuple[list[Command], str, int]:
        reply = await self._redis.xread(
            {self._key: cursor}, count=BATCH, block=block_ms
        )
        commands: list[Command] = []
        raw_count = 0
        for _key, entries in reply or ():
            for entry_id, fields in entries:
                raw_count += 1
                entry_id, fields = (
                    _text(entry_id),
                    {_text(k): _text(v) for k, v in fields.items()},
                )
                cursor = entry_id
                try:
                    commands.append(parse_command(fields))
                except InvalidCommand as error:
                    self.logger.error("skipping stream entry %s: %s", entry_id, error)
        return commands, cursor, raw_count


def _text(value: str | bytes) -> str:
    return value.decode() if isinstance(value, bytes) else value
