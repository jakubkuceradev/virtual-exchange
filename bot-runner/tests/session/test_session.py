"""A session against a fake exchange: a real WebSocket server and mocked REST."""

import asyncio
import time
from decimal import Decimal

import httpx2
import pytest
from fake_exchange import BOOK, TRADES, FakeExchange, frame, order, trade
from websockets.asyncio.server import serve

from bot_runner.host import HostError, InProcessHost, SubprocessHost
from bot_runner.session import Session, SessionConfig, StaticToken
from bot_runner.strategy import BaseStrategy, Place, Side
from bot_runner.transport import StreamRejected


class Recorder(BaseStrategy):
    def __init__(self, start_actions=()) -> None:
        self.start_actions = list(start_actions)
        self.events: list[tuple] = []
        self.rejects: list[str] = []

    def on_start(self, ctx):
        self.events.append(("start",))
        return self.start_actions

    def on_ob_change(self, book, ctx):
        self.events.append(("book", book.best_bid.price, book.best_ask.price))

    def on_trade(self, trade, ctx):
        self.events.append(("trade", trade.price))

    def on_order(self, order, ctx):
        self.events.append(("order", order.order_id, order.status.value))

    def on_fill(self, fill, ctx):
        self.events.append(("fill", fill.quantity))

    def on_reject(self, action, error, ctx):
        self.rejects.append(error)


async def until(predicate, timeout=5.0):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


def session_for(fake, port, strategy, cancel_on_exit=False, action_latency=None):
    config = SessionConfig(
        f"http://127.0.0.1:{port}",
        max_requests_per_second=None,
        cancel_on_exit=cancel_on_exit,
        action_latency=action_latency,
    )
    transport = httpx2.MockTransport(fake.handle)
    return Session(
        InProcessHost(strategy), config, StaticToken("token"), transport=transport
    )


async def drive(fake, strategy, scenario, cancel_on_exit=False, action_latency=None):
    """Run a session against the fake while ``scenario(session)`` drives it."""
    async with serve(fake.ws, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        session = session_for(fake, port, strategy, cancel_on_exit, action_latency)
        runner = asyncio.create_task(session.run_async())
        try:
            await scenario(session)
        finally:
            session.stop()
            await asyncio.wait_for(runner, 5)
        return session


def test_sync_callbacks_and_actions():
    fake = FakeExchange()
    place = Place(Side.BUY, Decimal("99.5"), Decimal("1"))
    strategy = Recorder(start_actions=[place])

    async def scenario(session):
        await until(lambda: fake.posts)
        assert fake.posts == [
            {
                "instrument_id": "ABC-USD",
                "side": "buy",
                "price": "99.5",
                "quantity": "1",
                "time_in_force": "GTC",
                "client_order_id": place.client_order_id,
            }
        ]
        assert session.unconfirmed == {"o1": place}
        assert session.context().pending == (place,)
        fake.send(frame("orders", "update", 1, 11, [order("o1", client="c")]))
        change = {"side": "buy", "price": "99.5", "quantity": "1"}
        fake.send(frame(BOOK, "update", 6, 11, [change]))
        fake.send(frame(TRADES, "update", 3, 12, [trade("100")]))
        await until(lambda: ("trade", Decimal("100")) in strategy.events)
        assert session.unconfirmed == {}
        assert list(session.context().open_orders) == ["o1"]

    session = asyncio.run(drive(fake, strategy, scenario))
    assert strategy.events == [
        ("start",),
        ("book", Decimal("99"), Decimal("101")),
        ("order", "o1", "open"),
        ("book", Decimal("99.5"), Decimal("101")),
        ("trade", Decimal("100")),
    ]
    assert session.balances.cash == Decimal("1000")
    assert session.balances.position == Decimal("2")


def test_actions_wait_out_the_action_latency():
    fake = FakeExchange()
    place = Place(Side.BUY, Decimal("99.5"), Decimal("1"))
    strategy = Recorder(start_actions=[place])

    async def scenario(session):
        await until(lambda: strategy.events)  # on_start returned the order
        decided = time.monotonic()
        await until(lambda: fake.posts)
        assert time.monotonic() - decided >= 0.25

    asyncio.run(drive(fake, strategy, scenario, action_latency=(0.3, 0.3)))
    with pytest.raises(ValueError, match="min <= max"):
        SessionConfig("http://x", action_latency=(0.2, 0.1))


def test_orders_on_other_instruments_are_not_the_sessions():
    fake = FakeExchange()
    elsewhere = {**order("x1"), "instrument_id": "XYZ-USD"}
    fake.orders = [order("o1"), elsewhere]
    strategy = Recorder()

    async def scenario(session):
        await until(lambda: strategy.events)
        assert list(session.open_orders) == ["o1"]
        other = {**order("x2"), "instrument_id": "XYZ-USD"}
        fake.send(frame("orders", "update", 1, 11, [other, order("o2")]))
        await until(lambda: ("order", "o2", "open") in strategy.events)

    session = asyncio.run(drive(fake, strategy, scenario))
    assert sorted(session.open_orders) == ["o1", "o2"]
    assert not [e for e in strategy.events if e[0] == "order" and e[1][0] == "x"]


def test_private_updates_in_the_snapshot_are_skipped_and_fills_settle():
    fake = FakeExchange()
    strategy = Recorder()

    async def scenario(session):
        await until(lambda: strategy.events)
        # Commit 10 is already in the account snapshot.
        fake.send(frame("orders", "update", 1, 10, [order("old")]))
        fill = {
            "fill_id": "f1",
            "trade_id": "t1",
            "order_id": "o9",
            "instrument_id": "ABC-USD",
            "side": "buy",
            "price": "99.5",
            "quantity": "1",
            "executed_at": "2026-11-26T10:00:01+00:00",
            "liquidity": "maker",
            "commit_version": 11,
        }
        fake.send(frame("fills", "update", 1, 11, [fill]))
        await until(lambda: ("fill", Decimal("1")) in strategy.events)

    session = asyncio.run(drive(fake, strategy, scenario))
    assert ("order", "old", "open") not in strategy.events
    assert session.balances.cash == Decimal("900.5")
    assert session.balances.position == Decimal("3")


@pytest.mark.parametrize(
    "broken",
    [
        frame(BOOK, "update", 7, 11, []),  # sequence 6 is missing
        frame("control", "heartbeat", 0, 11, {"channels": {BOOK: 6}}),
    ],
    ids=["gap", "stale-heartbeat"],
)
def test_reconnects_and_resynchronises(broken):
    fake = FakeExchange()
    strategy = Recorder()

    async def scenario(session):
        await until(lambda: strategy.events)
        fake.send(broken)
        await until(lambda: fake.connections == 2 and len(strategy.events) >= 3)

    asyncio.run(drive(fake, strategy, scenario))
    assert strategy.events.count(("start",)) == 1
    assert strategy.events.count(("book", Decimal("99"), Decimal("101"))) == 2


def test_resync_reports_orders_that_changed_while_disconnected():
    fake = FakeExchange()
    fake.orders = [order("o1", version=1)]
    strategy = Recorder()

    async def scenario(session):
        await until(lambda: "o1" in session.open_orders)
        fake.orders = [
            order("o1", status="filled", version=5, filled="1", remaining="0")
        ]
        fake.send(frame(BOOK, "update", 9, 11, []))  # gap
        await until(lambda: ("order", "o1", "filled") in strategy.events)

    session = asyncio.run(drive(fake, strategy, scenario))
    assert session.open_orders == {}


def test_refused_credentials_stop_the_session():
    fake = FakeExchange()
    fake.close_with = 4401

    async def run():
        async with serve(fake.ws, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            session = session_for(fake, port, Recorder())
            await asyncio.wait_for(session.run_async(), 5)

    with pytest.raises(StreamRejected) as refused:
        asyncio.run(run())
    assert refused.value.code == 4401
    assert fake.connections == 1


@pytest.mark.parametrize("lose_response", [False, True])
def test_uncertain_submission_reuses_its_client_id(lose_response):
    fake = FakeExchange()
    fake.fail_posts = 0 if lose_response else 1
    fake.lose_response = lose_response
    place = Place(Side.BUY, Decimal("99.5"), Decimal("1"))

    async def scenario(session):
        await until(lambda: session.unconfirmed)

    session = asyncio.run(drive(fake, Recorder([place]), scenario))
    assert {post["client_order_id"] for post in fake.posts} == {place.client_order_id}
    # Lost response: found by lookup, never resubmitted. Failed send: resent once.
    assert len(fake.posts) == (1 if lose_response else 2)
    assert session.unconfirmed == {"o1": place}


def test_rejections_reach_on_reject():
    fake = FakeExchange()
    fake.reject_code = "insufficient_funds"
    strategy = Recorder(
        [
            Place(Side.BUY, Decimal("99.999"), Decimal("1")),  # not on the tick grid
            Place(Side.BUY, Decimal("99.5"), Decimal("1")),
        ]
    )

    async def scenario(session):
        await until(lambda: len(strategy.rejects) == 2)

    asyncio.run(drive(fake, strategy, scenario))
    assert strategy.rejects == ["not_aligned_to_increments", "insufficient_funds"]
    assert len(fake.posts) == 1


def test_open_orders_are_cancelled_on_exit():
    fake = FakeExchange()
    fake.orders = [order("o1"), order("o2", status="filled", filled="1", remaining="0")]
    strategy = Recorder()

    async def scenario(session):
        await until(lambda: strategy.events)

    asyncio.run(drive(fake, strategy, scenario, cancel_on_exit=True))
    assert fake.deletes == ["o1"]


STUCK = """
import time
from decimal import Decimal
from bot_runner.strategy import BaseStrategy, Place, Side


class Stuck(BaseStrategy):
    def on_start(self, ctx):
        return Place(Side.BUY, Decimal("99.5"), Decimal("1"))

    def on_ob_change(self, book, ctx):
        time.sleep(10)  # never answers in time

    def on_trade(self, trade, ctx):
        return None

    def on_order(self, order, ctx):
        return None
"""


def test_a_stuck_worker_stops_the_session_and_its_orders_are_cancelled():
    fake = FakeExchange()
    fake.orders = [order("o1")]

    async def run():
        host = SubprocessHost("stuck", call_timeout=0.5)
        await host.start(STUCK)
        try:
            async with serve(fake.ws, "127.0.0.1", 0) as server:
                port = server.sockets[0].getsockname()[1]
                config = SessionConfig(
                    f"http://127.0.0.1:{port}", max_requests_per_second=None
                )
                transport = httpx2.MockTransport(fake.handle)
                session = Session(host, config, StaticToken("t"), transport=transport)
                await asyncio.wait_for(session.run_async(), 10)
        finally:
            await host.close()

    with pytest.raises(HostError, match="no reply within"):
        asyncio.run(run())
    assert len(fake.posts) == 1  # on_start's order went out before the stall
    assert fake.connections == 1  # stopped, not reconnected
    assert fake.deletes == ["o1"]  # cancel-on-exit still ran


def test_bootstrap_failure_does_not_crash_cancel_on_exit():
    from bot_runner.session import FatalError

    fake = FakeExchange()

    class Noop(BaseStrategy):
        def on_ob_change(self, book, ctx):
            return None

        def on_trade(self, trade, ctx):
            return None

        def on_order(self, order, ctx):
            return None

    async def run():
        config = SessionConfig(
            "http://exchange.test",
            instrument_id="NO-SUCH-INSTRUMENT",
            max_requests_per_second=None,
        )
        session = Session(
            InProcessHost(Noop()),
            config,
            StaticToken("t"),
            transport=httpx2.MockTransport(fake.handle),
        )
        await session.run_async()

    with pytest.raises(FatalError, match="NO-SUCH-INSTRUMENT"):
        asyncio.run(run())


def test_non_finite_decimal_is_not_aligned():
    from bot_runner.strategy import Instrument

    inst = Instrument("QC-EUR", "QC", "EUR", Decimal("0.01"), Decimal("0.1"))
    assert not inst.is_aligned(Decimal("NaN"), Decimal("1"))
    assert not inst.is_aligned(Decimal("1"), Decimal("Infinity"))
    assert not inst.is_aligned(Decimal("-Infinity"), Decimal("1"))
