"""A market maker that follows another venue: one bid and one ask around the
mid of the market it is shown.

Meant for an engine with an external market (``MARKET_BOOK_STREAM``): while
that market is fresh, ``ctx.book`` is its book, so the quotes track it. When
the engine falls back to the exchange's own book, the quotes stay where they
are rather than chase themselves.
"""

from decimal import Decimal

from bot_runner.strategy import BaseStrategy, CancelAll, Place, Side


class FollowMaker(BaseStrategy):
    half_spread = Decimal("5")  # quote currency either side of the mid
    size = Decimal("0.01")
    requote_after = Decimal("2")  # how far the mid may move before requoting

    def __init__(self) -> None:
        self.quoted_mid: Decimal | None = None

    def on_ob_change(self, book, ctx):
        mid = book.mid
        if ctx.market_source == "exchange" or mid is None:
            return None
        if ctx.open_orders or ctx.pending:
            moved = (
                self.quoted_mid is None
                or abs(mid - self.quoted_mid) > self.requote_after
            )
            return CancelAll() if moved else None
        self.quoted_mid = mid
        bid = ctx.instrument.align_price(mid - self.half_spread, Side.BUY)
        ask = ctx.instrument.align_price(mid + self.half_spread, Side.SELL)
        size = ctx.instrument.align_quantity(self.size)
        return [Place(Side.BUY, bid, size), Place(Side.SELL, ask, size)]

    def on_trade(self, trade, ctx):
        return None

    def on_order(self, order, ctx):
        return None
