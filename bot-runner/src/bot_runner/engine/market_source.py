"""An external venue's book and trades from Redis, kept current in a market.

The data service writes one entry per record, field ``data``, msgpack-encoded:

- book stream: ``{"coin", "time", "bids": {px: sz}, "asks": {px: sz}}``, best
  price first, ``time`` in epoch milliseconds;
- trades stream: ``{"side", "px", "sz", "hash", "tid", "time"}``, where ``side``
  is the aggressor's: ``B`` bought, ``A`` sold.

Reading starts at the newest entry of each stream.
"""

import logging
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import msgspec
from redis.asyncio import Redis

from bot_runner.session.external_market import ExternalMarket
from bot_runner.strategy.book import Book
from bot_runner.strategy.types import BookLevel, Side, Trade

FIELD = b"data"


class RedisMarketData:
    def __init__(
        self, redis: Redis, book_key: str, trades_key: str, block_ms: int = 5000
    ) -> None:
        self._redis = redis
        self._book_key = book_key
        self._trades_key = trades_key
        self._block_ms = block_ms
        self._ids: dict[str, str] | None = None  # last entry read, per stream
        self._decoder = msgspec.msgpack.Decoder()
        self.logger = logging.getLogger("bot_runner.engine.market")

    async def follow(self, market: ExternalMarket) -> None:
        """Publish every new book and trade to ``market``; returns on an error."""
        if self._ids is None:
            self._ids = {}
            for key in (self._book_key, self._trades_key):
                newest = await self._redis.xrevrange(key, count=1)
                self._ids[key] = _text(newest[0][0]) if newest else "0"
                if key == self._book_key:
                    self._apply(market, key, newest)
        while True:
            reply = await self._redis.xread(self._ids, block=self._block_ms)
            for key, entries in reply or ():
                key = _text(key)
                self._ids[key] = _text(entries[-1][0])
                # Only the newest book matters; every trade does.
                self._apply(
                    market, key, entries[-1:] if key == self._book_key else entries
                )

    def _apply(self, market: ExternalMarket, key: str, entries) -> None:
        for entry_id, fields in entries:
            try:
                record = self._decoder.decode(fields[FIELD])
                if key == self._book_key:
                    market.publish_book(_book(record), _time(record["time"]))
                else:
                    market.publish_trade(_trade(market.source, record))
            except (KeyError, TypeError, ValueError, ArithmeticError) as error:
                self.logger.error(
                    "skipping %s entry %s: %r", key, _text(entry_id), error
                )


def _book(record: dict[str, Any]) -> Book:
    def levels(side: dict[str, str]) -> tuple[BookLevel, ...]:
        return tuple(BookLevel(Decimal(px), Decimal(sz)) for px, sz in side.items())

    return Book(levels(record["bids"]), levels(record["asks"]))


def _trade(source: str, record: dict[str, Any]) -> Trade:
    aggressor = Side.BUY if record["side"] == "B" else Side.SELL
    return Trade(
        trade_id=f"{source}:{record['tid']}",
        price=Decimal(record["px"]),
        quantity=Decimal(record["sz"]),
        side=aggressor.opposite,  # Trade.side is the resting (maker) side
        executed_at=_time(record["time"]),
        maker_order_id="",
        taker_order_id="",
    )


def _time(milliseconds: int) -> datetime:
    return datetime.fromtimestamp(milliseconds / 1000, UTC)


def _text(value: str | bytes) -> str:
    return value.decode() if isinstance(value, bytes) else value
