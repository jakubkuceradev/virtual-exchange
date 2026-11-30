import asyncio
import time
from collections import deque

from data.config import (
    COIN,
    LOG_STATS_EVERY,
    TRADE_BACKLOG,
    TRADE_SPACING,
    SubscribeType,
)
from data.streams.base import BaseStream

TRADE_FIELDS = ("side", "px", "sz", "hash", "tid", "time")


class TradesStream(BaseStream):
    """Hyperliquid trades -> one Redis stream entry per trade.

    Trades arrive in batches. They are queued and written ``TRADE_SPACING``
    apart by a writer task, so the WebSocket keeps being read meanwhile; a
    trade after a quiet spell is written at once. Past ``TRADE_BACKLOG``
    waiting trades the oldest are dropped.
    """

    SUBSCRIBE_TYPE = SubscribeType.TRADES
    STREAM_KEY = "hyperliquid_trades"
    TOUCHES_HEARTBEAT = False

    def __init__(self, coin: str = COIN):
        super().__init__(coin)
        self.backlog: deque[dict] = deque(maxlen=TRADE_BACKLOG)
        self.dropped = 0
        self._waiting = asyncio.Event()
        self._writer: asyncio.Task | None = None
        self._warned_at = float("-inf")

    def process(self, data: list[dict]) -> list[dict]:
        return [{field: trade[field] for field in TRADE_FIELDS} for trade in data]

    async def sink(self, records: list[dict]) -> None:
        """Queue the trades for the writer; returns at once."""
        overflow = max(0, len(self.backlog) + len(records) - TRADE_BACKLOG)
        if overflow:
            self.dropped += overflow
            now = time.monotonic()
            if now - self._warned_at >= LOG_STATS_EVERY:
                self._warned_at = now
                self.logger.warning(
                    "trade backlog full; %d trades dropped so far", self.dropped
                )
        self.backlog.extend(records)
        self._waiting.set()
        if self._writer is None or self._writer.done():
            self._writer = asyncio.create_task(self._write())

    async def _write(self) -> None:
        while True:
            await self._waiting.wait()
            while self.backlog:
                trade = self.backlog.popleft()
                try:
                    await BaseStream.sink(self, [trade])
                except Exception:
                    self.logger.exception("could not write trade %s", trade["tid"])
                await asyncio.sleep(TRADE_SPACING)
            self._waiting.clear()
