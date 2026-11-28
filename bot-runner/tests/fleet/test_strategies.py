"""The fleet strategies, called directly with hand-made contexts."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType

from bot_runner.host.loader import load_strategy_class
from bot_runner.strategy import (
    Balances,
    Book,
    BookLevel,
    CancelAll,
    Context,
    Instrument,
    Order,
    OrderStatus,
    Place,
    Side,
    TimeInForce,
)

D = Decimal
STRATEGIES = Path(__file__).parents[2] / "fleet" / "strategies"
BTC = Instrument("BTC-SIM", "BTC", "USD", D("0.1"), D("0.001"))
T0 = datetime(2026, 11, 28, 12, tzinfo=UTC)


def strategy(file: str, tmp_path, **params):
    source = (STRATEGIES / file).read_text() + f"\nPARAMS = {params!r}\n"
    return load_strategy_class(source, tmp_path)()


def book(bid: str, ask: str, bid_size="1", ask_size="1") -> Book:
    return Book((BookLevel(D(bid), D(bid_size)),), (BookLevel(D(ask), D(ask_size)),))


def ctx(the_book, *, at=T0, position="0", orders=(), source="hyperliquid"):
    return Context(
        "mm",
        BTC,
        the_book,
        MappingProxyType({o.order_id: o for o in orders}),
        (),
        Balances(D("0"), D(position)),
        at,
        source,
    )


def shape(orders):
    """Side, price, size (and time in force) without the random client IDs."""
    if isinstance(orders, Place):
        return (orders.side, orders.price, orders.quantity, orders.time_in_force)
    return [(o.side, o.price, o.quantity) for o in orders]


def resting(price: str, side=Side.BUY) -> Order:
    return Order(
        "o1",
        None,
        side,
        D(price),
        D("0.01"),
        D("0"),
        D("0.01"),
        D("0"),
        D("0"),
        OrderStatus.OPEN,
        TimeInForce.GTC,
        T0,
        1,
    )


# ---- Market maker ----


def test_the_maker_quotes_levels_around_the_mid(tmp_path):
    mm = strategy(
        "market_maker.py",
        tmp_path,
        half_spread_bps=10,
        level_step_bps=10,
        levels=2,
        size="0.01",
        size_step="0.01",
    )
    orders = mm.on_ob_change(book("59990", "60010"), ctx(book("59990", "60010")))
    assert shape(orders) == [
        (Side.BUY, D("59940.0"), D("0.01")),  # 60000 less 10 bps
        (Side.SELL, D("60060.0"), D("0.01")),
        (Side.BUY, D("59880.0"), D("0.02")),  # 20 bps, bigger
        (Side.SELL, D("60120.0"), D("0.02")),
    ]


def test_a_spread_in_ticks_quotes_one_or_two_ticks_wide(tmp_path):
    mm = strategy(
        "market_maker.py", tmp_path, half_spread_ticks=1, level_step_bps=1, levels=2
    )
    on_tick = book("59990", "60010")  # fair 60000.00, on a tick
    assert [o.price for o in mm.on_ob_change(on_tick, ctx(on_tick))] == [
        D("59999.9"),
        D("60000.1"),
        D("59993.9"),  # further levels still step in bps
        D("60006.1"),
    ]
    between = book("59990.0", "60010.1")  # fair 60000.05, between ticks
    quotes = mm.on_ob_change(between, ctx(between))[:2]
    assert [o.price for o in quotes] == [D("60000.0"), D("60000.1")]


def test_inventory_skews_the_quotes_and_a_full_position_stops_buying(tmp_path):
    mm = strategy(
        "market_maker.py",
        tmp_path,
        half_spread_bps=10,
        levels=1,
        skew_bps_per_btc=100,
        max_position="0.5",
    )
    b = book("59990", "60010")
    # 0.2 BTC long moves the centre 20 bps down, to 59880.
    long = mm.on_ob_change(b, ctx(b, position="0.2"))
    assert [o.price for o in long] == [D("59820.1"), D("59939.9")]
    full = strategy("market_maker.py", tmp_path, levels=1, max_position="0.5")
    assert [o.side for o in full.on_ob_change(b, ctx(b, position="0.5"))] == [Side.SELL]


def test_the_maker_requotes_after_the_price_moves_and_ignores_its_own_book(tmp_path):
    mm = strategy(
        "market_maker.py", tmp_path, half_spread_bps=10, levels=1, requote_bps=2
    )
    b = book("59990", "60010")
    mm.on_ob_change(b, ctx(b))
    quoted = [resting("59940.0")]
    small = book("59995", "60015")  # 0.8 bps: keep
    assert mm.on_ob_change(small, ctx(small, orders=quoted)) is None
    big = book("60020", "60040")  # 5 bps: pull, once
    assert mm.on_ob_change(big, ctx(big, orders=quoted)) == CancelAll()
    assert mm.on_ob_change(big, ctx(big, orders=quoted)) is None
    assert mm.on_ob_change(big, ctx(big, source="exchange")) is None


def test_the_microprice_leans_toward_the_thinner_side(tmp_path):
    mm = strategy("market_maker.py", tmp_path, fair="microprice")
    assert mm.fair_price(book("100", "101", "1", "3")) == D("100.25")


# ---- Taker ----


def feed(taker, mids, start=T0, step=1.0):
    """Show the taker one book per mid, ``step`` seconds apart; last result."""
    result = None
    for i, mid in enumerate(mids):
        at = start + timedelta(seconds=step * i)
        b = book(str(D(mid) - 1), str(D(mid) + 1))
        result = taker.on_ob_change(b, ctx(b, at=at))
    return result


def test_momentum_buys_a_rising_market_through_the_ask(tmp_path):
    taker = strategy(
        "taker.py",
        tmp_path,
        fast_seconds=2,
        slow_seconds=10,
        entry_bps=3,
        size="0.01",
        max_position="0.05",
        slippage_bps=10,
    )
    flat = feed(taker, ["60000"] * 11)  # warm, no signal
    assert flat is None
    order = feed(taker, ["60100"], start=T0 + timedelta(seconds=11))
    # The ask (60101) plus 10 bps (60.10), rounded up to the tick.
    assert shape(order) == (Side.BUY, D("60161.2"), D("0.01"), TimeInForce.IOC)


def test_mean_reversion_sells_the_same_move(tmp_path):
    taker = strategy(
        "taker.py",
        tmp_path,
        mode="mean_reversion",
        fast_seconds=2,
        slow_seconds=10,
        entry_bps=3,
        slippage_bps=10,
    )
    feed(taker, ["60000"] * 11)
    order = feed(taker, ["60100"], start=T0 + timedelta(seconds=11))
    assert order.side is Side.SELL and order.time_in_force is TimeInForce.IOC


def test_the_taker_waits_for_warm_up_cooldown_and_never_trades_its_own_book(tmp_path):
    taker = strategy(
        "taker.py",
        tmp_path,
        fast_seconds=2,
        slow_seconds=10,
        entry_bps=3,
        cooldown_seconds=30,
    )
    assert feed(taker, ["60000", "60100", "60200"]) is None  # not warm yet
    taker = strategy(
        "taker.py",
        tmp_path,
        fast_seconds=2,
        slow_seconds=10,
        entry_bps=3,
        cooldown_seconds=30,
    )
    feed(taker, ["60000"] * 11)
    assert feed(taker, ["60100"], start=T0 + timedelta(seconds=11)) is not None
    assert feed(taker, ["60200"], start=T0 + timedelta(seconds=13)) is None  # cooling
    b = book("60300", "60302")
    assert (
        taker.on_ob_change(b, ctx(b, at=T0 + timedelta(seconds=60), source="exchange"))
        is None
    )
