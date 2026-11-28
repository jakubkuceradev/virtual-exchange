"""The engine's reader turns the data service's Redis records into a market."""

import asyncio
from datetime import UTC, datetime
from decimal import Decimal

import fakeredis
import msgspec

from bot_runner.engine.market_source import RedisMarketData
from bot_runner.session.external_market import ExternalMarket
from bot_runner.strategy import Side

BOOK, TRADES = "hyperliquid_ob_snapshot_fast", "hyperliquid_trades"
MS = 1_764_324_000_000  # 2025-11-28T10:00:00Z
encode = msgspec.msgpack.Encoder().encode


def book(bid: str) -> dict:
    return {
        "data": encode(
            {
                "coin": "BTC",
                "time": MS,
                "bids": {bid: "1.5", "99": "2"},
                "asks": {"101": "3"},
            }
        )
    }


def trade(tid: int, side: str) -> dict:
    record = {
        "side": side,
        "px": "100.5",
        "sz": "0.25",
        "hash": "0x",
        "tid": tid,
        "time": MS,
    }
    return {"data": encode(record)}


async def wait(predicate):
    async with asyncio.timeout(5):
        while not predicate():
            await asyncio.sleep(0.01)


def test_books_and_trades_reach_the_market_from_the_newest_entry():
    async def main():
        redis = fakeredis.FakeAsyncRedis()
        await redis.xadd(BOOK, book("98"))
        await redis.xadd(BOOK, book("100"))
        await redis.xadd(TRADES, trade(1, "B"))  # older than the reader: skipped
        market = ExternalMarket("hyperliquid")
        reader = RedisMarketData(redis, BOOK, TRADES, block_ms=50)
        task = asyncio.create_task(reader.follow(market))
        try:
            await wait(lambda: market.book is not None)
            assert market.book_version == 1  # only the newest book
            assert [lv.price for lv in market.book.bids] == [
                Decimal("100"),
                Decimal("99"),
            ]
            assert market.book_at == datetime(2025, 11, 28, 10, tzinfo=UTC)

            await redis.xadd(TRADES, {"data": b"not msgpack"})
            await redis.xadd(TRADES, trade(2, "B"))
            await redis.xadd(TRADES, trade(3, "A"))
            await wait(lambda: market.trade_count == 2)
            (_, bought), (_, sold) = market.trades_after(0)
        finally:
            task.cancel()
        return bought, sold

    bought, sold = asyncio.run(main())
    assert (bought.trade_id, bought.price, bought.quantity) == (
        "hyperliquid:2",
        Decimal("100.5"),
        Decimal("0.25"),
    )
    # A buyer took liquidity, so the resting (maker) side was the sell.
    assert (bought.side, bought.aggressor_side) == (Side.SELL, Side.BUY)
    assert sold.side is Side.BUY
