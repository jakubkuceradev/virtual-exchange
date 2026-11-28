"""The engine's mutable book, built from the exchange's snapshot and updates."""

from collections.abc import Iterable
from decimal import Decimal
from typing import Any

from bot_runner.strategy.book import Book
from bot_runner.strategy.types import BookLevel, Side


class OrderBook:
    """Aggregated price levels; ``snapshot()`` gives strategies an immutable copy."""

    def __init__(self) -> None:
        self._bids: dict[Decimal, Decimal] = {}
        self._asks: dict[Decimal, Decimal] = {}
        self.version = 0  # changes whenever the book does

    def replace(self, bids: Iterable[dict[str, Any]], asks: Iterable[dict[str, Any]]):
        self._bids = {Decimal(lv["price"]): Decimal(lv["quantity"]) for lv in bids}
        self._asks = {Decimal(lv["price"]): Decimal(lv["quantity"]) for lv in asks}
        self.version += 1

    def apply(self, changes: Iterable[dict[str, Any]]) -> None:
        """Apply absolute level quantities; zero removes the level."""
        for change in changes:
            side = self._bids if Side(change["side"]) is Side.BUY else self._asks
            price, quantity = Decimal(change["price"]), Decimal(change["quantity"])
            if quantity:
                side[price] = quantity
            else:
                side.pop(price, None)
        self.version += 1

    def snapshot(self) -> Book:
        return Book(
            tuple(
                BookLevel(p, self._bids[p]) for p in sorted(self._bids, reverse=True)
            ),
            tuple(BookLevel(p, self._asks[p]) for p in sorted(self._asks)),
        )
