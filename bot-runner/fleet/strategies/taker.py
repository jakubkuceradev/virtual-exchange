"""Fleet taker: takes directional positions from the market it follows.

Keeps a fast and a slow exponential average of the followed mid and compares
them (in basis points of the slow one). ``momentum`` goes long when the fast
average is above the slow one by ``entry_bps`` and short when below;
``mean_reversion`` does the opposite. Inside ``exit_bps`` it goes flat. It
moves toward the target position ``size`` at a time with immediate-or-cancel
orders on this exchange, priced ``slippage_bps`` through the followed best
price, at most once per ``cooldown_seconds``. It trades only while it follows
the external market, never on the exchange's own book. Price cap: it skips a
trade while this exchange's best price on the side it would take is more than
``max_deviation_bps`` from the followed mid (a stale or broken quote).

The launcher sets ``PARAMS`` per bot (appended to this file); anything not
given takes its value from ``DEFAULTS``.
"""

import math
from decimal import Decimal

from bot_runner.strategy import BaseStrategy, Place, Side, TimeInForce

DEFAULTS = {
    "mode": "momentum",  # or "mean_reversion"
    "fast_seconds": 10,
    "slow_seconds": 60,
    "entry_bps": 3,
    "exit_bps": 1,
    "size": "0.01",  # BTC per order
    "max_position": "0.05",  # BTC, either way
    "slippage_bps": 10,
    "cooldown_seconds": 5,
    "max_deviation_bps": 50,  # this exchange's best price from the followed mid
}
PARAMS: dict = {}

BPS = Decimal("0.0001")


class FleetTaker(BaseStrategy):
    timer_interval = 1.0

    def __init__(self) -> None:
        p = {**DEFAULTS, **PARAMS}
        self.direction = 1 if p["mode"] == "momentum" else -1
        self.fast_tau = float(p["fast_seconds"])
        self.slow_tau = float(p["slow_seconds"])
        self.entry = float(p["entry_bps"])
        self.exit = float(p["exit_bps"])
        self.size = Decimal(str(p["size"]))
        self.max_position = Decimal(str(p["max_position"]))
        self.slippage = Decimal(str(p["slippage_bps"])) * BPS
        self.cooldown = float(p["cooldown_seconds"])
        self.max_deviation = Decimal(str(p["max_deviation_bps"])) * BPS
        self.fast: float | None = None
        self.slow: float | None = None
        self.started_at = None
        self.updated_at = None
        self.traded_at = None
        self.target = Decimal(0)

    def on_ob_change(self, book, ctx):
        if ctx.market_source == "exchange" or book.mid is None:
            return None
        self.update(float(book.mid), ctx.now)
        return self.trade(ctx)

    def on_timer(self, ctx):
        if ctx.market_source == "exchange":
            return None
        return self.trade(ctx)

    def on_trade(self, trade, ctx):
        return None

    def on_order(self, order, ctx):
        return None

    def update(self, mid: float, now) -> None:
        if self.fast is None or self.slow is None or self.updated_at is None:
            self.fast = self.slow = mid
            self.started_at = self.updated_at = now
            return
        elapsed = max((now - self.updated_at).total_seconds(), 0.0)
        self.updated_at = now
        self.fast += (mid - self.fast) * (1 - math.exp(-elapsed / self.fast_tau))
        self.slow += (mid - self.slow) * (1 - math.exp(-elapsed / self.slow_tau))

    def signal_bps(self) -> float | None:
        if self.fast is None or not self.slow:
            return None
        return (self.fast - self.slow) / self.slow * 10_000

    def trade(self, ctx):
        signal = self.signal_bps()
        warm = self.started_at is not None and (
            (ctx.now - self.started_at).total_seconds() >= self.slow_tau
        )
        if signal is None or not warm:
            return None
        if abs(signal) >= self.entry:
            side = 1 if signal > 0 else -1
            self.target = self.max_position * side * self.direction
        elif abs(signal) <= self.exit:
            self.target = Decimal(0)
        if ctx.pending or ctx.open_orders:
            return None
        if (
            self.traded_at
            and (ctx.now - self.traded_at).total_seconds() < self.cooldown
        ):
            return None
        gap = self.target - ctx.balances.position
        size = ctx.instrument.align_quantity(min(abs(gap), self.size))
        if size <= 0:
            return None
        book = ctx.book
        if gap > 0 and book.best_ask is not None:
            side, reference = Side.BUY, book.best_ask.price * (1 + self.slippage)
        elif gap < 0 and book.best_bid is not None:
            side, reference = Side.SELL, book.best_bid.price * (1 - self.slippage)
        else:
            return None
        if self.off_market(side, ctx):
            return None
        # Rounded toward a worse price, so the limit never undercuts the slippage.
        price = ctx.instrument.align_price(reference, side.opposite)
        self.traded_at = ctx.now
        return Place(side, price, size, TimeInForce.IOC)

    def off_market(self, side: Side, ctx) -> bool:
        """This exchange's best price to take is too far from the followed mid."""
        mine = (
            ctx.exchange_book.best_ask
            if side is Side.BUY
            else ctx.exchange_book.best_bid
        )
        mid = ctx.book.mid
        if mine is None or mid is None:
            return False  # nothing to take; the IOC order simply expires
        return abs(mine.price - mid) > mid * self.max_deviation
