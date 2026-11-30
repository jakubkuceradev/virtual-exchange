"""Fleet copier: randomly repeats the followed market's trades on this exchange.

For each trade on the followed market it rolls a die and, with probability
``probability``, sends an immediate-or-cancel order on the trade's aggressor
side, priced ``slippage_bps`` through this exchange's best price. It copies
only while the engine follows the external market, never the exchange's own
trades.

Size gate: the followed market is far deeper than this exchange, so a copy
is sized to this exchange's book, not the followed trade. It starts from
``size_ratio`` of the trade's size, kept between ``min_size`` and
``max_size``, and is then cut to ``book_share`` of the volume resting on this
exchange within the order's limit price. A copy smaller than ``min_size``
after the cut (a thin or empty book) is skipped, as is one that would take
the position beyond ``max_position``; a bot at its limit only copies trades in
the other direction.

Price cap: a copy is skipped when this exchange's best price on the side it
would take is more than ``max_deviation_bps`` from the followed market's mid
(a stale or broken quote, such as a bot quoting at a seed price), and its
limit never goes beyond that band, so it can only trade near the followed
price.

The launcher sets ``PARAMS`` per bot (appended to this file); anything not
given takes its value from ``DEFAULTS``.
"""

import random
from decimal import Decimal

from bot_runner.strategy import BaseStrategy, Place, Side, TimeInForce

DEFAULTS = {
    "probability": 0.1,  # chance to copy each followed trade
    "size_ratio": "1",  # of the followed trade's size
    "min_size": "0.001",  # BTC
    "max_size": "0.02",  # BTC
    "max_position": "0.2",  # BTC, either way
    "slippage_bps": 5,
    "book_share": "0.3",  # of the volume this exchange shows within the limit
    "max_deviation_bps": 50,  # from the followed mid, for the best price and limit
    "seed": None,  # fixes the dice, for tests
}
PARAMS: dict = {}

BPS = Decimal("0.0001")


class FleetCopier(BaseStrategy):
    def __init__(self) -> None:
        p = {**DEFAULTS, **PARAMS}
        self.probability = float(p["probability"])
        self.size_ratio = Decimal(str(p["size_ratio"]))
        self.min_size = Decimal(str(p["min_size"]))
        self.max_size = Decimal(str(p["max_size"]))
        self.max_position = Decimal(str(p["max_position"]))
        self.slippage = Decimal(str(p["slippage_bps"])) * BPS
        self.book_share = Decimal(str(p["book_share"]))
        self.max_deviation = Decimal(str(p["max_deviation_bps"])) * BPS
        self.dice = random.Random(p["seed"])

    def on_ob_change(self, book, ctx):
        return None

    def on_order(self, order, ctx):
        return None

    def on_trade(self, trade, ctx):
        if ctx.market_source == "exchange" or ctx.pending:
            return None
        if self.dice.random() >= self.probability:
            return None
        side = trade.aggressor_side
        book = ctx.exchange_book
        levels = book.asks if side is Side.BUY else book.bids
        if not levels:
            return None
        mid = ctx.book.mid  # the followed market's
        if mid is None or abs(levels[0].price - mid) > mid * self.max_deviation:
            return None
        sign = 1 if side is Side.BUY else -1
        band = mid * (1 + sign * self.max_deviation)
        reference = levels[0].price * (1 + sign * self.slippage)
        reference = min(reference, band) if side is Side.BUY else max(reference, band)
        # Rounded toward a worse price, so the limit never undercuts the slippage.
        price = ctx.instrument.align_price(reference, side.opposite)
        size = ctx.instrument.align_quantity(
            min(
                max(trade.quantity * self.size_ratio, self.min_size),
                self.max_size,
                self.book_share * within(levels, price, side),
            )
        )
        if size <= 0 or size < self.min_size:
            return None
        position = ctx.balances.position
        if abs(position + sign * size) > self.max_position:
            return None
        return Place(side, price, size, TimeInForce.IOC)


def within(levels, limit: Decimal, side: Side) -> Decimal:
    """Volume resting at prices an order on ``side`` limited to ``limit`` reaches."""
    total = Decimal(0)
    for level in levels:
        if level.price > limit if side is Side.BUY else level.price < limit:
            break
        total += level.quantity
    return total
