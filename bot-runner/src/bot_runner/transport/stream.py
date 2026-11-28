"""The exchange WebSocket: envelopes, fragmented bundles, sequences, close codes.

One connection carries one subscription. The reader task drains the socket
into an unbounded local queue so a slow strategy never makes the exchange drop
the connection for a full send backlog.
"""

import asyncio
import json
from dataclasses import dataclass
from typing import Any

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed

# 4401/4403: bad token or missing grant; 1008: the runner broke the protocol.
# Reconnecting cannot fix these.
FATAL_CLOSE_CODES = frozenset({1008, 4401, 4403})
MAX_MESSAGE_BYTES = 4 * 1024 * 1024  # the exchange sends at most 1 MiB per message


class StreamRejected(Exception):
    """The exchange refused the subscription; do not reconnect."""

    def __init__(self, code: int | None, reason: str) -> None:
        super().__init__(f"subscription refused (close {code}: {reason or '-'})")
        self.code = code
        self.reason = reason


class StreamLost(Exception):
    """The stream ended or became unreliable; reconnect and resynchronise."""


@dataclass(frozen=True, slots=True)
class Message:
    """One complete bundle; fragments are already joined."""

    process_id: str
    channel: str
    type: str
    sequence: int
    commit_id: int
    payload: Any


class Assembler:
    """Join ``payload_fragment`` parts into whole messages."""

    def __init__(self) -> None:
        self._key: tuple | None = None
        self._fragments: list[str] = []

    def feed(self, raw: str | bytes) -> Message | None:
        try:
            envelope = json.loads(raw)
            key = (
                envelope["process_id"],
                envelope["channel"],
                envelope["type"],
                envelope["sequence"],
                envelope["commit_id"],
            )
            part, parts = envelope["part"], envelope["parts"]
        except (ValueError, KeyError, TypeError) as error:
            raise StreamLost(f"malformed envelope: {error!r}") from None
        if parts == 1:
            if self._key is not None:
                raise StreamLost("bundle interrupted by another message")
            return Message(*key, envelope.get("payload"))
        if part == 1:
            if self._key is not None:
                raise StreamLost("bundle interrupted by another bundle")
            self._key, self._fragments = key, []
        elif key != self._key or part != len(self._fragments) + 1:
            raise StreamLost("bundle parts out of order")
        self._fragments.append(envelope["payload_fragment"])
        if part < parts:
            return None
        payload = json.loads("".join(self._fragments))
        self._key, self._fragments = None, []
        return Message(*key, payload)


class Sequences:
    """Per-channel sequence checks; any gap means a resync."""

    def __init__(self, baselines: dict[str, int]) -> None:
        self._last = dict(baselines)

    def advance(self, message: Message) -> None:
        expected = self._last.get(message.channel, 0) + 1
        if message.sequence != expected:
            raise StreamLost(
                f"gap on {message.channel}: expected {expected}, got {message.sequence}"
            )
        self._last[message.channel] = message.sequence

    def check(self, baselines: dict[str, int]) -> None:
        """Heartbeats queue behind updates, so their baselines must match."""
        for channel, sequence in baselines.items():
            if self._last.get(channel) != sequence:
                raise StreamLost(
                    f"heartbeat shows {channel} at {sequence}, "
                    f"received {self._last.get(channel)}"
                )


class Stream:
    """One subscription; use as ``async with``; ``get`` returns None on stop."""

    def __init__(
        self,
        url: str,
        channels: tuple[str, ...],
        token: str | None,
        open_timeout: float = 10.0,
    ) -> None:
        self._url = url
        self._request: dict[str, Any] = {"type": "subscribe", "channels": channels}
        if token is not None:
            self._request["token"] = token
        self._open_timeout = open_timeout
        self._queue: asyncio.Queue[Message | BaseException | None] = asyncio.Queue()
        self._socket: ClientConnection | None = None
        self._reader: asyncio.Task | None = None

    async def __aenter__(self) -> Stream:
        self._socket = await connect(
            self._url, open_timeout=self._open_timeout, max_size=MAX_MESSAGE_BYTES
        )
        try:
            # Never log this frame: it carries the token.
            await self._socket.send(json.dumps(self._request))
        except BaseException:
            await self._socket.close()
            raise
        self._reader = asyncio.create_task(self._read(self._socket))
        return self

    async def __aexit__(self, *exc_info) -> None:
        if self._reader is not None:
            self._reader.cancel()
            await asyncio.gather(self._reader, return_exceptions=True)
        if self._socket is not None:
            await self._socket.close()

    async def get(self, timeout: float) -> Message | None:
        """Next message, None after ``interrupt``; raises on loss or refusal."""
        item = await asyncio.wait_for(self._queue.get(), timeout)
        if isinstance(item, BaseException):
            raise item
        return item

    def drain(self) -> list[Message | None]:
        """Everything already received, without waiting."""
        items = []
        while not self._queue.empty():
            item = self._queue.get_nowait()
            if isinstance(item, BaseException):
                # Deliver what came before the failure; raise it on the next get.
                self._queue.put_nowait(item)
                break
            items.append(item)
        return items

    def interrupt(self) -> None:
        self._queue.put_nowait(None)

    async def _read(self, socket: ClientConnection) -> None:
        assembler = Assembler()
        try:
            async for raw in socket:
                message = assembler.feed(raw)
                if message is not None:
                    self._queue.put_nowait(message)
        except StreamLost as error:
            self._queue.put_nowait(error)
            return
        except ConnectionClosed:
            pass
        self._queue.put_nowait(_closed(socket.close_code, socket.close_reason))


def _closed(code: int | None, reason: str | None) -> Exception:
    if code in FATAL_CLOSE_CODES:
        return StreamRejected(code, reason or "")
    return StreamLost(f"connection closed (code {code}: {reason or '-'})")
