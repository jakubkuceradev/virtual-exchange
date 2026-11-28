"""The order book as a strategy sees it: an immutable snapshot."""

from dataclasses import dataclass
from decimal import Decimal

from bot_runner.strategy.types import BookLevel


@dataclass(frozen=True, slots=True)
class Book:
    bids: tuple[BookLevel, ...] = ()  # best (highest) price first
    asks: tuple[BookLevel, ...] = ()  # best (lowest) price first

    @property
    def best_bid(self) -> BookLevel | None:
        return self.bids[0] if self.bids else None

    @property
    def best_ask(self) -> BookLevel | None:
        return self.asks[0] if self.asks else None

    @property
    def mid(self) -> Decimal | None:
        if not (self.bids and self.asks):
            return None
        return (self.bids[0].price + self.asks[0].price) / 2

    @property
    def spread(self) -> Decimal | None:
        if not (self.bids and self.asks):
            return None
        return self.asks[0].price - self.bids[0].price
