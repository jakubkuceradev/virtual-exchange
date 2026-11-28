"""The in-process host: events map to callbacks, failures are contained."""

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from types import MappingProxyType

from bot_runner.host import (
    BookChanged,
    InProcessHost,
    Rejected,
    Started,
    TimerFired,
)
from bot_runner.strategy import (
    Balances,
    BaseStrategy,
    Book,
    Context,
    Instrument,
    Place,
    Side,
)

CTX = Context(
    "bot",
    Instrument("ABC-USD", "ABC", "USD", Decimal("0.01"), Decimal("0.1")),
    Book(),
    MappingProxyType({}),
    (),
    Balances(Decimal(0), Decimal(0)),
    datetime.now(UTC),
)
PLACE = Place(Side.BUY, Decimal("1"), Decimal("1"))


class Strategy(BaseStrategy):
    timer_interval = 2.0

    def __init__(self):
        self.calls = []

    def on_start(self, ctx):
        self.calls.append("start")
        return PLACE

    def on_ob_change(self, book, ctx):
        self.calls.append(("book", book is ctx.book))

    def on_trade(self, trade, ctx):
        return None

    def on_order(self, order, ctx):
        return None

    def on_timer(self, ctx):
        raise RuntimeError("strategy bug")

    def on_reject(self, action, error, ctx):
        self.calls.append(("reject", error))
        return [PLACE]  # ignored: rejections never produce actions


def call(host, event):
    return asyncio.run(host.call(event, CTX))


def test_events_reach_their_callbacks():
    strategy = Strategy()
    host = InProcessHost(strategy)
    assert host.timer_interval == 2.0
    assert call(host, Started()) == [PLACE]
    assert call(host, BookChanged()) == []
    assert call(host, Rejected(PLACE, "insufficient_funds")) == []
    assert strategy.calls == ["start", ("book", True), ("reject", "insufficient_funds")]


def test_strategy_failures_give_no_actions():
    assert call(InProcessHost(Strategy()), TimerFired()) == []
