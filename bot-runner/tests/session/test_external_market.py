"""Strategies see another venue's market while it is fresh, else the exchange's."""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx2
from fake_exchange import TRADES, FakeExchange, frame, trade
from websockets.asyncio.server import serve

from bot_runner.host import InProcessHost
from bot_runner.session import Session, SessionConfig, StaticToken
from bot_runner.session.external_market import ExternalMarket
from bot_runner.strategy import BaseStrategy, Book, BookLevel, Side, Trade

D = Decimal


def book(bid: str, ask: str) -> Book:
    return Book((BookLevel(D(bid), D("2")),), (BookLevel(D(ask), D("3")),))


def external_trade(price: str) -> Trade:
    now = datetime.now(UTC)
    return Trade(f"hyperliquid:{price}", D(price), D("1"), Side.SELL, now, "", "")


class Watcher(BaseStrategy):
    def __init__(self) -> None:
        self.events: list[tuple] = []

    def on_start(self, ctx):
        self.events.append(("start", ctx.market_source, ctx.book.best_bid.price))

    def on_ob_change(self, book, ctx):
        self.events.append(("book", ctx.market_source, book.best_bid.price))

    def on_trade(self, trade, ctx):
        self.events.append(("trade", ctx.market_source, trade.price))

    def on_order(self, order, ctx):
        return None


async def until(predicate, timeout=5.0):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


def test_the_external_market_is_used_while_fresh_with_exchange_fallback():
    fake = FakeExchange()  # its book: bid 99, ask 101
    strategy = Watcher()
    market = ExternalMarket("hyperliquid")
    market.publish_book(book("90000", "90001"), datetime.now(UTC))
    market.publish_trade(external_trade("1"))  # before the session: not news

    async def main():
        async with serve(fake.ws, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            session = Session(
                InProcessHost(strategy),
                SessionConfig(f"http://127.0.0.1:{port}", max_requests_per_second=None),
                StaticToken("token"),
                transport=httpx2.MockTransport(fake.handle),
                market=market,
            )
            runner = asyncio.create_task(session.run_async())
            try:
                await until(lambda: session.started.is_set())
                # External updates reach the strategy; exchange trades do not.
                fake.send(frame(TRADES, "update", 3, 12, [trade("100")]))
                market.publish_trade(external_trade("90000.5"))
                market.publish_book(book("90002", "90003"), datetime.now(UTC))
                await until(
                    lambda: ("book", "hyperliquid", D("90002")) in strategy.events
                )
                context = session.context()
                assert context.market_source == "hyperliquid"
                # The exchange's own book stays visible beside the followed one.
                assert context.exchange_book.best_bid.price == D("99")

                # No external book for 5 s: back to the exchange's book and trades.
                market.book_at = datetime.now(UTC) - timedelta(seconds=6)
                await until(lambda: ("book", "exchange", D("99")) in strategy.events)
                fake.send(frame(TRADES, "update", 4, 13, [trade("100.5")]))
                await until(
                    lambda: ("trade", "exchange", D("100.5")) in strategy.events
                )

                # Fresh again: back to the external market.
                market.publish_book(book("90010", "90011"), datetime.now(UTC))
                await until(
                    lambda: ("book", "hyperliquid", D("90010")) in strategy.events
                )
            finally:
                session.stop()
                await asyncio.wait_for(runner, 5)

    asyncio.run(main())
    assert strategy.events == [
        ("start", "hyperliquid", D("90000")),
        ("book", "hyperliquid", D("90000")),
        ("trade", "hyperliquid", D("90000.5")),
        ("book", "hyperliquid", D("90002")),
        ("book", "exchange", D("99")),
        ("trade", "exchange", D("100.5")),
        ("book", "hyperliquid", D("90010")),
    ]


def test_without_external_data_the_exchange_market_is_used():
    fake = FakeExchange()
    strategy = Watcher()
    market = ExternalMarket("hyperliquid")  # nothing published yet

    async def main():
        async with serve(fake.ws, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            session = Session(
                InProcessHost(strategy),
                SessionConfig(f"http://127.0.0.1:{port}", max_requests_per_second=None),
                StaticToken("token"),
                transport=httpx2.MockTransport(fake.handle),
                market=market,
            )
            runner = asyncio.create_task(session.run_async())
            try:
                await until(lambda: session.started.is_set())
                fake.send(frame(TRADES, "update", 3, 12, [trade("100")]))
                await until(lambda: ("trade", "exchange", D("100")) in strategy.events)
            finally:
                session.stop()
                await asyncio.wait_for(runner, 5)

    asyncio.run(main())
    assert strategy.events[0] == ("start", "exchange", D("99"))
