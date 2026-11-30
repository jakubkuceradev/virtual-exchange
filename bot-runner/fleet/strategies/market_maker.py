"""Fleet market maker: quotes around a fair price, on this exchange.

Quotes ``levels`` bids and asks around a fair price (a book's mid or
microprice), the first ``half_spread_bps`` or ``half_spread_ticks`` away,
shifted against its inventory, and requotes when the fair
price moves by ``requote_bps``, the quotes are older than ``max_quote_age``
seconds, or one of them was filled. A requote is incremental: resting
quotes already at a wanted price stay, only the others are cancelled, and only
the missing ones are placed, in one go (cancels first, so old and new never
trade with each other). A fill thus re-places just the filled level, and a
small move shifts just the edge of the ladder; the rest never leaves the book.
It stops adding to a side once its position reaches ``max_position``.

Quotes are post-only: a ladder that would reach someone else's resting quote
on this exchange is shifted back to one tick behind it, keeping its spacing.
Makers that briefly disagree on the fair price (one has requoted, another
not yet; different inventory skews) then queue beside each other instead of
trading with each other and sweeping the top of the book.

``reference`` picks the book: ``followed`` (the external market the engine
follows; while the engine falls back to the exchange's own book the maker
leaves its quotes alone rather than chase itself) or ``exchange`` (this
exchange's own book, leaving out price levels that hold only the maker's own
orders, so it prices off everyone else and quotes in either case).

The launcher sets ``PARAMS`` per bot (appended to this file); anything not
given takes its value from ``DEFAULTS``.
"""

from decimal import Decimal

from bot_runner.strategy import BaseStrategy, BookLevel, Cancel, Place, Side

DEFAULTS = {
    "half_spread_bps": 5,  # distance of the first level from the fair price
    # Instead, in ticks of this exchange: 1 quotes a 1-2 tick spread.
    "half_spread_ticks": None,
    "level_step_bps": 3,  # extra distance for each further level
    "level_step_ticks": None,  # instead, in ticks of this exchange
    "levels": 2,
    "size": "0.01",  # BTC at the first level
    "size_step": "0",  # extra BTC for each further level
    "skew_bps_per_btc": 20,  # quotes move this far against each BTC held
    "max_position": "0.5",  # BTC, either way
    "requote_bps": 2,
    "max_quote_age": 30,  # seconds
    "fair": "mid",  # or "microprice"
    "reference": "followed",  # or "exchange"
}
PARAMS: dict = {}

BPS = Decimal("0.0001")


class FleetMarketMaker(BaseStrategy):
    timer_interval = 1.0

    def __init__(self) -> None:
        p = {**DEFAULTS, **PARAMS}
        self.half_spread = Decimal(str(p["half_spread_bps"])) * BPS
        ticks = p["half_spread_ticks"]
        self.half_spread_ticks = None if ticks is None else Decimal(str(ticks))
        self.level_step = Decimal(str(p["level_step_bps"])) * BPS
        step_ticks = p["level_step_ticks"]
        self.level_step_ticks = None if step_ticks is None else Decimal(str(step_ticks))
        self.levels = int(p["levels"])
        self.size = Decimal(str(p["size"]))
        self.size_step = Decimal(str(p["size_step"]))
        self.skew = Decimal(str(p["skew_bps_per_btc"])) * BPS
        self.max_position = Decimal(str(p["max_position"]))
        self.requote = Decimal(str(p["requote_bps"])) * BPS
        self.max_quote_age = float(p["max_quote_age"])
        self.use_microprice = p["fair"] == "microprice"
        self.on_exchange = p["reference"] == "exchange"
        self.quoted_fair: Decimal | None = None
        self.quoted_at = None
        #: Client IDs of the latest quotes, and orders already asked to cancel.
        self.quote_ids: set[str] = set()
        self.cancelled: set[str] = set()
        #: The last ladder was shifted behind someone else's quote; it is
        #: re-evaluated on every refresh until it no longer is.
        self.held_back = False

    def fair_price(self, ctx) -> Decimal | None:
        if self.on_exchange:
            bid = others_best(ctx.exchange_book.bids, ctx, Side.BUY)
            ask = others_best(ctx.exchange_book.asks, ctx, Side.SELL)
        else:
            bid, ask = ctx.book.best_bid, ctx.book.best_ask
        if bid is None or ask is None:
            return None
        total = bid.quantity + ask.quantity
        if not self.use_microprice or total <= 0:
            return (bid.price + ask.price) / 2
        return (bid.price * ask.quantity + ask.price * bid.quantity) / total

    def on_ob_change(self, book, ctx):
        return self.refresh(ctx)

    def on_timer(self, ctx):
        return self.refresh(ctx)

    def on_trade(self, trade, ctx):
        return None

    def on_order(self, order, ctx):
        # A fill or a confirmed quote: re-place a taken level at once rather
        # than at the next followed book (~0.5 s) or timer.
        return self.refresh(ctx)

    def refresh(self, ctx):
        if ctx.pending or (ctx.market_source == "exchange" and not self.on_exchange):
            return None
        fair = self.fair_price(ctx)
        if fair is None:
            return None
        self.cancelled &= set(ctx.open_orders)  # forget finished orders
        live = [o for o in ctx.open_orders.values() if o.order_id not in self.cancelled]
        current = [o for o in live if o.client_order_id in self.quote_ids]
        complete = len(current) == len(self.quote_ids) == len(live)
        if complete and not self.held_back and not self.stale(fair, ctx):
            return None
        # Keep what is already where it should be; cancel the rest, then place
        # what is missing.
        spare: dict[tuple[Side, Decimal], list] = {}
        for order in live:
            spare.setdefault((order.side, order.limit_price), []).append(order)
        kept, places = [], []
        for quote in self.quote(fair, ctx):
            resting = spare.get((quote.side, quote.price))
            if resting:
                kept.append(resting.pop())
            else:
                places.append(quote)
        unwanted = [order for orders in spare.values() for order in orders]
        self.cancelled.update(order.order_id for order in unwanted)
        self.quote_ids = {o.client_order_id for o in kept} | {
            q.client_order_id for q in places
        }
        return [*(Cancel(o.order_id) for o in unwanted), *places] or None

    def stale(self, fair: Decimal, ctx) -> bool:
        if self.quoted_fair is None or self.quoted_at is None:
            return True
        moved = abs(fair - self.quoted_fair) / self.quoted_fair
        age = (ctx.now - self.quoted_at).total_seconds()
        return moved > self.requote or age > self.max_quote_age

    def quote(self, fair: Decimal, ctx):
        position = ctx.balances.position
        center = fair * (1 - self.skew * position)  # long: quote lower to sell
        tick = ctx.instrument.price_increment
        if self.half_spread_ticks is None:
            inner = center * self.half_spread
        else:
            # Half a tick less: rounding outwards to the tick adds up to one.
            inner = (self.half_spread_ticks - Decimal("0.5")) * tick
        bids, asks = [], []
        for level in range(self.levels):
            if self.level_step_ticks is None:
                distance = inner + center * self.level_step * level
            else:
                distance = inner + self.level_step_ticks * tick * level
            size = ctx.instrument.align_quantity(self.size + self.size_step * level)
            if size <= 0:
                continue
            if position < self.max_position:
                bids.append(
                    (ctx.instrument.align_price(center - distance, Side.BUY), size)
                )
            if position > -self.max_position:
                asks.append(
                    (ctx.instrument.align_price(center + distance, Side.SELL), size)
                )
        # Post-only: stay a tick behind others' best quote on the other side.
        self.held_back = False
        other_ask = others_best(ctx.exchange_book.asks, ctx, Side.SELL)
        if bids and other_ask is not None:
            excess = bids[0][0] - (other_ask.price - tick)
            if excess > 0:
                bids = [(price - excess, size) for price, size in bids]
                self.held_back = True
        other_bid = others_best(ctx.exchange_book.bids, ctx, Side.BUY)
        if asks and other_bid is not None:
            excess = (other_bid.price + tick) - asks[0][0]
            if excess > 0:
                asks = [(price + excess, size) for price, size in asks]
                self.held_back = True
        orders = []
        for level in range(max(len(bids), len(asks))):
            if level < len(bids):
                orders.append(Place(Side.BUY, *bids[level]))
            if level < len(asks):
                orders.append(Place(Side.SELL, *asks[level]))
        self.quoted_fair, self.quoted_at = fair, ctx.now
        return orders


def others_best(levels, ctx, side: Side) -> BookLevel | None:
    """The best level once the maker's own open orders are taken out of it."""
    own: dict[Decimal, Decimal] = {}
    for order in ctx.open_orders.values():
        if order.side is side:
            price = order.limit_price
            own[price] = own.get(price, Decimal(0)) + order.remaining_quantity
    for level in levels:
        rest = level.quantity - own.get(level.price, Decimal(0))
        if rest > 0:
            return BookLevel(level.price, rest)
    return None
