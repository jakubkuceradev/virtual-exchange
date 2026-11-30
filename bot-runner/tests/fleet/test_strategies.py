"""The fleet strategies, called directly with hand-made contexts."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType

from bot_runner.host.loader import load_strategy_class
from bot_runner.strategy import (
    Balances,
    Book,
    BookLevel,
    Cancel,
    Context,
    Instrument,
    Order,
    OrderStatus,
    Place,
    Side,
    TimeInForce,
    Trade,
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


def ctx(
    the_book, *, at=T0, position="0", orders=(), source="hyperliquid", exchange=None
):
    return Context(
        "mm",
        BTC,
        the_book,
        MappingProxyType({o.order_id: o for o in orders}),
        (),
        Balances(D("0"), D(position)),
        at,
        source,
        exchange_book=the_book if exchange is None else exchange,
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


def test_levels_can_step_in_ticks(tmp_path):
    mm = strategy(
        "market_maker.py",
        tmp_path,
        half_spread_ticks=1,
        level_step_ticks=1,
        levels=3,
        skew_bps_per_btc=0,
    )
    b = book("59990", "60010")  # fair 60000.00
    assert [o.price for o in mm.on_ob_change(b, ctx(b))] == [
        D("59999.9"),
        D("60000.1"),
        D("59999.8"),
        D("60000.2"),
        D("59999.7"),
        D("60000.3"),
    ]


def test_quotes_never_reach_another_makers_quote(tmp_path):
    mm = strategy(
        "market_maker.py",
        tmp_path,
        half_spread_ticks=1,
        level_step_ticks=1,
        levels=2,
        skew_bps_per_btc=0,
    )
    followed = book("59990", "60010")  # fair 60000.00: bid 59999.9, ask 60000.1
    # Another maker still asks 59999.5 and bids 59999.2 on this exchange.
    exchange = book("59999.2", "59999.5")
    quotes = mm.on_ob_change(followed, ctx(followed, exchange=exchange))
    assert [(o.side, o.price) for o in quotes] == [
        (Side.BUY, D("59999.4")),  # a tick behind their ask, ladder kept
        (Side.SELL, D("60000.1")),
        (Side.BUY, D("59999.3")),
        (Side.SELL, D("60000.2")),
    ]
    # Their ask goes while the followed price stays: the bids move back up.
    resting = resting_quotes(quotes)
    gone = book("59999.2", "60010")
    actions = mm.on_ob_change(followed, ctx(followed, exchange=gone, orders=resting))
    placed = [a for a in actions if isinstance(a, Place)]
    assert [o.price for o in placed] == [D("59999.9"), D("59999.8")]
    held = [replace(o, order_id=f"h{i}") for i, o in enumerate(resting_quotes(placed))]
    kept = [o for o in resting if o.side is Side.SELL]
    # Back where it wants to be: nothing more to do until the price moves.
    assert (
        mm.on_ob_change(followed, ctx(followed, exchange=gone, orders=kept + held))
        is None
    )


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
    # 0.2 BTC long moves the centre 20 bps down, to 59880 (an empty book here:
    # nothing on this exchange to stay behind).
    long = mm.on_ob_change(b, ctx(b, position="0.2", exchange=Book()))
    assert [o.price for o in long] == [D("59820.1"), D("59939.9")]
    full = strategy("market_maker.py", tmp_path, levels=1, max_position="0.5")
    assert [o.side for o in full.on_ob_change(b, ctx(b, position="0.5"))] == [Side.SELL]


def resting_quotes(quotes) -> list[Order]:
    """The maker's placed quotes as the exchange reports them, IDs q0, q1..."""
    return [
        replace(
            resting(str(q.price), q.side),
            order_id=f"q{i}",
            client_order_id=q.client_order_id,
            quantity=q.quantity,
            remaining_quantity=q.quantity,
        )
        for i, q in enumerate(quotes)
    ]


def test_the_maker_replaces_its_quotes_in_one_go_after_the_price_moves(tmp_path):
    mm = strategy(
        "market_maker.py", tmp_path, half_spread_bps=10, levels=1, requote_bps=2
    )
    b = book("59990", "60010")
    quoted = resting_quotes(mm.on_ob_change(b, ctx(b)))
    small = book("59995", "60015")  # 0.8 bps: keep
    assert mm.on_ob_change(small, ctx(small, orders=quoted)) is None
    big = book("60020", "60040")  # 5 bps: cancel both and quote anew, at once
    actions = mm.on_ob_change(big, ctx(big, orders=quoted))
    assert actions[:2] == [Cancel("q0"), Cancel("q1")]
    assert shape(actions[2:]) == [
        (Side.BUY, D("59969.9"), D("0.01")),
        (Side.SELL, D("60090.1"), D("0.01")),
    ]
    # Until the cancels confirm, the old quotes are not cancelled twice.
    new = [
        replace(o, order_id=f"n{i}") for i, o in enumerate(resting_quotes(actions[2:]))
    ]
    assert mm.on_ob_change(big, ctx(big, orders=quoted + new)) is None
    assert mm.on_ob_change(big, ctx(big, source="exchange")) is None


def test_a_filled_quote_is_replaced_and_the_rest_stays(tmp_path):
    mm = strategy(
        "market_maker.py", tmp_path, half_spread_bps=10, levels=1, skew_bps_per_btc=0
    )
    b = book("59990", "60010")
    bid, ask = resting_quotes(mm.on_ob_change(b, ctx(b)))
    # The ask was taken; the price has not moved. Only the ask is placed again.
    actions = mm.on_ob_change(b, ctx(b, orders=[bid], position="-0.01"))
    assert shape(actions) == [(Side.SELL, ask.limit_price, ask.quantity)]
    # It reacts to the fill itself, not only to the next book.
    filled = replace(ask, status=OrderStatus.FILLED, remaining_quantity=D("0"))
    on_fill = mm.on_order(filled, ctx(b, orders=[bid], position="-0.01"))
    assert shape(on_fill) == shape(actions)
    again = [bid, replace(resting_quotes(actions)[0], order_id="n0")]
    assert mm.on_ob_change(b, ctx(b, orders=again, position="-0.01")) is None


def test_a_small_move_shifts_only_the_edge_of_a_tick_ladder(tmp_path):
    mm = strategy(
        "market_maker.py",
        tmp_path,
        half_spread_ticks=1,
        level_step_ticks=1,
        levels=3,
        skew_bps_per_btc=0,
        requote_bps=0,
    )
    b = book("59990", "60010")  # fair 60000.00: bids 59999.9-.7, asks 60000.1-.3
    quoted = resting_quotes(mm.on_ob_change(b, ctx(b)))
    up = book("59990.1", "60010.1")  # fair one tick higher
    actions = mm.on_ob_change(up, ctx(up, orders=quoted))
    by_price = {o.limit_price: o.order_id for o in quoted}
    # The lowest bid and lowest ask go; one bid and one ask arrive above.
    assert set(actions[:2]) == {
        Cancel(by_price[D("59999.7")]),
        Cancel(by_price[D("60000.1")]),
    }
    assert shape(actions[2:]) == [
        (Side.BUY, D("60000.0"), D("0.01")),
        (Side.SELL, D("60000.4"), D("0.01")),
    ]


def test_the_microprice_leans_toward_the_thinner_side(tmp_path):
    mm = strategy("market_maker.py", tmp_path, fair="microprice")
    assert mm.fair_price(ctx(book("100", "101", "1", "3"))) == D("100.25")


# ---- Taker ----


def feed(taker, mids, start=T0, step=1.0):
    """Show the taker one book per mid, ``step`` seconds apart; last result."""
    result = None
    for i, mid in enumerate(mids):
        at = start + timedelta(seconds=step * i)
        b = book(str(D(mid) - 1), str(D(mid) + 1))
        result = taker.on_ob_change(b, ctx(b, at=at))
    return result


def test_an_exchange_maker_prices_off_others_on_this_exchange(tmp_path):
    mm = strategy(
        "market_maker.py", tmp_path, half_spread_bps=10, levels=1, reference="exchange"
    )
    followed = book("90000", "90010")  # ignored
    # Its own 0.01 bid rests on top of 59999; others bid 59990 and ask 60010.
    mine = resting("59999")
    exchange = Book(
        (BookLevel(D("59999"), D("0.01")), BookLevel(D("59990"), D("1"))),
        (BookLevel(D("60010"), D("1")),),
    )
    view = ctx(followed, exchange=exchange, orders=[mine])
    assert mm.fair_price(view) == D("60000")  # its own level left out
    # It quotes on the exchange's own book too, where followers stand still.
    fresh = strategy(
        "market_maker.py", tmp_path, half_spread_bps=10, levels=1, reference="exchange"
    )
    on_exchange = ctx(exchange, source="exchange")
    assert [o.side for o in fresh.on_ob_change(exchange, on_exchange)] == [
        Side.BUY,
        Side.SELL,
    ]


# ---- Copier ----


def hyperliquid_trade(aggressor: Side, quantity: str) -> Trade:
    return Trade(
        "hyperliquid:1", D("60000"), D(quantity), aggressor.opposite, T0, "", ""
    )


def test_the_copier_repeats_a_followed_trade_through_this_exchanges_price(tmp_path):
    cp = strategy(
        "copier.py",
        tmp_path,
        probability=1,
        max_size="0.02",
        slippage_bps=10,
        book_share="1",
    )
    view = ctx(book("59995", "60005"), exchange=book("59990", "60010"))
    # A 0.5 BTC buy is copied at the size cap, 10 bps through this ask.
    buy = cp.on_trade(hyperliquid_trade(Side.BUY, "0.5"), view)
    assert shape(buy) == (Side.BUY, D("60070.1"), D("0.02"), TimeInForce.IOC)
    sell = cp.on_trade(hyperliquid_trade(Side.SELL, "0.0001"), view)
    assert shape(sell) == (Side.SELL, D("59930.0"), D("0.001"), TimeInForce.IOC)


def test_the_copier_sizes_to_the_volume_within_its_limit(tmp_path):
    cp = strategy(
        "copier.py",
        tmp_path,
        probability=1,
        max_size="1",
        slippage_bps=10,
        book_share="0.5",
        min_size="0.002",
    )
    asks = (
        BookLevel(D("60010"), D("0.004")),
        BookLevel(D("60050"), D("0.006")),  # inside the limit of 60070.1
        BookLevel(D("60100"), D("5")),  # beyond it: not counted
    )
    followed = book("60000", "60010")
    view = ctx(followed, exchange=Book((BookLevel(D("59990"), D("1")),), asks))
    # Half of the 0.010 BTC within reach, not the followed trade's 0.5.
    buy = cp.on_trade(hyperliquid_trade(Side.BUY, "0.5"), view)
    assert buy.quantity == D("0.005")
    thin = Book((), (BookLevel(D("60010"), D("0.003")),))  # half is under min_size
    thin_view = ctx(followed, exchange=thin)
    assert cp.on_trade(hyperliquid_trade(Side.BUY, "0.5"), thin_view) is None
    # No bids on this exchange: nothing to sell into, whatever the followed book.
    assert cp.on_trade(hyperliquid_trade(Side.SELL, "0.5"), thin_view) is None


def test_the_copier_only_trades_near_the_followed_price(tmp_path):
    cp = strategy(
        "copier.py",
        tmp_path,
        probability=1,
        slippage_bps=100,
        max_deviation_bps=50,
        book_share="1",
    )
    followed = book("59995", "60005")  # mid 60000
    buy = hyperliquid_trade(Side.BUY, "0.01")
    # A stray ask at 100.5 (a bot quoting at its seed price) is not taken.
    broken = book("99.5", "100.5")
    assert cp.on_trade(buy, ctx(followed, exchange=broken)) is None
    # Nor an ask 60 bps above the followed mid.
    high = book("59990", "60360")
    assert cp.on_trade(buy, ctx(followed, exchange=high)) is None
    # 100 bps of slippage is cut back to the band: 50 bps above 60000.
    near = cp.on_trade(buy, ctx(followed, exchange=book("59990", "60010")))
    assert near.price == D("60300.0")


def test_the_copier_rolls_dice_keeps_its_limit_and_ignores_its_own_book(tmp_path):
    b = book("59990", "60010")
    buy = hyperliquid_trade(Side.BUY, "0.01")
    never = strategy("copier.py", tmp_path, probability=0)
    assert never.on_trade(buy, ctx(b)) is None
    cp = strategy("copier.py", tmp_path, probability=1, max_position="0.1")
    assert cp.on_trade(buy, ctx(b, position="0.1")) is None  # at the limit
    assert cp.on_trade(hyperliquid_trade(Side.SELL, "0.01"), ctx(b, position="0.1"))
    assert cp.on_trade(buy, ctx(b, source="exchange")) is None
    some = strategy("copier.py", tmp_path, probability=0.3, seed=1)
    copied = sum(some.on_trade(buy, ctx(b)) is not None for _ in range(1000))
    assert 250 < copied < 350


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


def test_the_taker_skips_a_book_far_from_the_followed_price(tmp_path):
    taker = strategy("taker.py", tmp_path, max_deviation_bps=50)
    followed = book("59995", "60005")
    assert taker.off_market(Side.BUY, ctx(followed, exchange=book("99.5", "100.5")))
    assert not taker.off_market(
        Side.BUY, ctx(followed, exchange=book("59990", "60010"))
    )
    assert not taker.off_market(Side.SELL, ctx(followed, exchange=Book()))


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
