"""Read-only state handed to every strategy callback."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

from bot_runner.strategy.actions import Place
from bot_runner.strategy.book import Book
from bot_runner.strategy.types import Balances, Instrument, Order, Side


@dataclass(frozen=True, slots=True)
class Context:
    """A snapshot taken just before the callback; changing it changes nothing."""

    account_id: str
    instrument: Instrument
    book: Book
    open_orders: Mapping[str, Order]  # by order ID, as last seen on the stream
    pending: tuple[Place, ...]  # accepted, not yet seen on the orders stream
    balances: Balances  # totals, reserved amounts included
    now: datetime
    #: Where ``book`` and ``on_trade`` come from: ``exchange``, or an external
    #: venue such as ``hyperliquid`` on engines configured with one.
    market_source: str = "exchange"
    #: This exchange's own book for the instrument, always, including the
    #: bot's own orders; the same as ``book`` when ``market_source`` is
    #: ``exchange``.
    exchange_book: Book = Book()

    def orders_on(self, side: Side) -> list[Order]:
        """Open orders on one side, best price first."""
        orders = [o for o in self.open_orders.values() if o.side is side]
        return sorted(orders, key=lambda o: o.limit_price, reverse=side is Side.BUY)
