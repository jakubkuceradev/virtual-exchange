"""A minimal market maker: one bid and one ask around a fair price.

Run with ``bot-runner --path examples market_maker:MarketMaker``.
"""

from decimal import Decimal

from bot_runner.strategy import BaseStrategy, CancelAll, Context, Place, Side


class MarketMaker(BaseStrategy):
    timer_interval = 5.0
    half_spread = Decimal("0.50")
    size = Decimal("1")
    seed_price = Decimal("100")  # used until the market has a book or a trade

    def __init__(self) -> None:
        self.fair = self.seed_price

    def follow_book(self, ctx: Context) -> None:
        if ctx.book.mid is not None:
            self.fair = ctx.book.mid

    def quote(self, ctx: Context):
        if ctx.open_orders or ctx.pending:
            return None
        self.follow_book(ctx)
        bid = ctx.instrument.align_price(self.fair - self.half_spread, Side.BUY)
        ask = ctx.instrument.align_price(self.fair + self.half_spread, Side.SELL)
        return [Place(Side.BUY, bid, self.size), Place(Side.SELL, ask, self.size)]

    def on_start(self, ctx):
        return self.quote(ctx)

    def on_ob_change(self, book, ctx):
        return None

    def on_trade(self, trade, ctx):
        self.fair = trade.price
        return None

    def on_order(self, order, ctx):
        # Requote once both sides are gone (filled or cancelled).
        return self.quote(ctx)

    def on_timer(self, ctx):
        # Re-centre: pull both quotes; on_order requotes once they are gone.
        self.follow_book(ctx)
        prices = [o.limit_price for o in ctx.open_orders.values()]
        if prices and abs(sum(prices) / len(prices) - self.fair) > self.half_spread:
            return CancelAll()
        return self.quote(ctx)
