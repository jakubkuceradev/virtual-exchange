"""Strategies in worker processes: codec, loader, and the real subprocess."""

import asyncio
import json
import logging
from datetime import UTC, datetime
from decimal import Decimal
from types import MappingProxyType

import pytest

from bot_runner.host import (
    BookChanged,
    Filled,
    HostError,
    OrderChanged,
    Rejected,
    Started,
    StrategyError,
    SubprocessHost,
    TimerFired,
    TradeHappened,
    load_strategy_class,
)
from bot_runner.host.wire import (
    decode_action,
    decode_context,
    decode_event,
    encode,
    encode_action,
    encode_event,
)
from bot_runner.strategy import (
    Balances,
    Book,
    BookLevel,
    Cancel,
    CancelAll,
    Context,
    Fill,
    Instrument,
    Liquidity,
    Order,
    OrderStatus,
    Place,
    Side,
    TimeInForce,
    Trade,
)

NOW = datetime(2026, 11, 28, 10, 0, tzinfo=UTC)
ORDER = Order(
    "o1",
    None,
    Side.BUY,
    Decimal("99.5"),
    Decimal("1"),
    Decimal("0"),
    Decimal("1"),
    Decimal("0"),
    Decimal("0"),
    OrderStatus.OPEN,
    TimeInForce.GTC,
    NOW,
    3,
)
CTX = Context(
    "acct",
    Instrument("ABC-USD", "ABC", "USD", Decimal("0.01"), Decimal("0.1")),
    Book(
        (BookLevel(Decimal("99"), Decimal("2")),),
        (BookLevel(Decimal("101"), Decimal("3")),),
    ),
    MappingProxyType({"o1": ORDER}),
    (Place(Side.SELL, Decimal("101"), Decimal("1")),),
    Balances(Decimal("1000"), Decimal("2")),
    NOW,
)

CALLBACKS = """
    def on_ob_change(self, book, ctx):
        return None

    def on_trade(self, trade, ctx):
        return None

    def on_order(self, order, ctx):
        return None
"""
QUOTER = (
    """
import os
from decimal import Decimal
from bot_runner.strategy import BaseStrategy, Cancel, Place, Side


class Helper(BaseStrategy):  # abstract: callbacks missing
    pass


class Quoter(Helper):
    timer_interval = 5.0

    def on_start(self, ctx):
        print("hello from the strategy")  # must not corrupt the protocol
        # Report what the worker can see, through the only channel it has.
        seen = os.environ.get("BOT_TOKEN", "-") + "|" + str(sorted(os.listdir(".")))
        return [Place(Side.BUY, ctx.book.best_bid.price, Decimal("1")), Cancel(seen)]

    def on_timer(self, ctx):
        raise RuntimeError("broken callback")

    def on_fill(self, fill, ctx):
        import time
        time.sleep(float(fill.fill_id))  # a slow callback

    def on_reject(self, action, error, ctx):
        os._exit(3)  # the worker dies
"""
    + CALLBACKS
)


# ---- Codec -------------------------------------------------------------------


def roundtrip(value):
    return json.loads(json.dumps(value))


def test_context_events_and_actions_survive_json():
    ctx = decode_context(roundtrip(encode(CTX)))
    assert (ctx.account_id, ctx.instrument, ctx.book) == (
        CTX.account_id,
        CTX.instrument,
        CTX.book,
    )
    assert dict(ctx.open_orders) == {"o1": ORDER}
    assert (ctx.pending, ctx.balances, ctx.now) == (CTX.pending, CTX.balances, NOW)
    fill = Fill(
        "f1", "t1", "o1", Side.BUY, Decimal("1"), Decimal("1"), Liquidity.MAKER, NOW, 4
    )
    trade = Trade("t1", Decimal("1"), Decimal("1"), Side.SELL, NOW, "m", "t")
    for event in (
        Started(),
        BookChanged(),
        TimerFired(),
        Filled(fill),
        OrderChanged(ORDER),
        TradeHappened(trade),
        Rejected(Cancel("o1"), "order_finished"),
    ):
        assert decode_event(roundtrip(encode_event(event))) == event
    for action in (
        Place(Side.BUY, Decimal("1.5"), Decimal("2"), TimeInForce.IOC),
        Cancel("o1"),
        CancelAll(),
    ):
        assert decode_action(roundtrip(encode_action(action))) == action


# ---- Loader ------------------------------------------------------------------


def test_loader_picks_the_one_concrete_strategy_defined_in_the_file(tmp_path):
    assert load_strategy_class(QUOTER, tmp_path).__name__ == "Quoter"
    assert load_strategy_class(QUOTER, tmp_path, "Quoter").__name__ == "Quoter"
    with pytest.raises(StrategyError):
        load_strategy_class(QUOTER, tmp_path, "Helper")  # abstract


@pytest.mark.parametrize(
    "code",
    [
        "x = 1\n",
        QUOTER + "\n\nclass Second(Quoter):\n    pass\n",
        "from bot_runner.strategy import BaseStrategy\n",
        "def broken(:\n",
        "raise RuntimeError('boom')\n",
    ],
    ids=["none", "two", "imported-only", "syntax", "import-error"],
)
def test_loader_refuses_sources_without_exactly_one_strategy(tmp_path, code):
    with pytest.raises(StrategyError):
        load_strategy_class(code, tmp_path)


# ---- The real worker ---------------------------------------------------------


def fill(seconds):
    return Filled(
        Fill(
            str(seconds),
            "t",
            "o1",
            Side.BUY,
            Decimal(1),
            Decimal(1),
            Liquidity.MAKER,
            NOW,
            1,
        )
    )


def test_worker_runs_callbacks_in_its_own_clean_process(monkeypatch, caplog):
    monkeypatch.setenv("BOT_TOKEN", "engine-secret")

    async def scenario():
        host = SubprocessHost("t", call_timeout=5)
        await host.start(QUOTER)
        try:
            assert (host.strategy_class, host.timer_interval) == ("Quoter", 5.0)
            place, cancel = await host.call(Started(), CTX)
            assert place == Place(
                Side.BUY,
                Decimal("99"),
                Decimal("1"),
                client_order_id=place.client_order_id,
            )
            token, files = cancel.order_id.split("|")
            assert token == "-"  # the engine's environment does not reach it
            listing = [name.strip(" '[]") for name in files.split(",")]
            assert sorted(n.split("_strategy_")[0] for n in listing) == [
                "__pycache__",
                "bot_runner",
            ]  # only its own strategy file, in a fresh directory
            # A raising callback gives no actions and the worker keeps going.
            assert await host.call(TimerFired(), CTX) == []
            assert await host.call(BookChanged(), CTX) == []
        finally:
            await host.close()

    with caplog.at_level(logging.INFO, "bot_runner.worker.t"):
        asyncio.run(scenario())
    assert "hello from the strategy" in caplog.text
    assert "broken callback" in caplog.text


@pytest.mark.parametrize(
    "event, reason",
    [(fill(3), "no reply within"), (Rejected(CancelAll(), "x"), r"exited \(code 3\)")],
    ids=["too-slow", "crash"],
)
def test_a_failed_worker_is_killed_and_stays_failed(event, reason):
    async def scenario():
        host = SubprocessHost("t", call_timeout=0.5)
        await host.start(QUOTER)
        try:
            with pytest.raises(HostError, match=reason):
                await host.call(event, CTX)
            assert host._process.returncode is not None
            with pytest.raises(HostError):
                await host.call(BookChanged(), CTX)
        finally:
            await host.close()

    asyncio.run(scenario())


def test_unusable_strategy_code_is_refused_at_start():
    async def scenario():
        host = SubprocessHost("t")
        with pytest.raises(StrategyError, match="found none"):
            await host.start("x = 1\n")
        assert host._process.returncode is not None

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "bad_interval",
    ['"5"', "-1.0", "0", 'float("nan")', 'float("inf")', "True"],
)
def test_invalid_timer_interval_is_refused_at_start(bad_interval):
    source = f"""
from bot_runner.strategy import BaseStrategy

class BadTimer(BaseStrategy):
    timer_interval = {bad_interval}
    def on_ob_change(self, book, ctx): return None
    def on_trade(self, trade, ctx): return None
    def on_order(self, order, ctx): return None
"""

    async def scenario():
        host = SubprocessHost("t")
        with pytest.raises(StrategyError, match="timer_interval"):
            await host.start(source)
        assert host._process.returncode is not None

    asyncio.run(scenario())
