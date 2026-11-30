"""Immutable records a strategy sees, parsed from the exchange's wire format."""

from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from enum import StrEnum
from typing import Any


class Side(StrEnum):
    BUY = "buy"
    SELL = "sell"

    @property
    def opposite(self) -> Side:
        return Side.SELL if self is Side.BUY else Side.BUY


class TimeInForce(StrEnum):
    GTC = "GTC"  # the unfilled remainder rests on the book
    IOC = "IOC"  # the unfilled remainder is cancelled at once


class OrderStatus(StrEnum):
    OPEN = "open"
    PARTIALLY_FILLED = "partially_filled"
    FILLED = "filled"
    CANCELLED = "cancelled"


class Liquidity(StrEnum):
    MAKER = "maker"
    TAKER = "taker"


@dataclass(frozen=True, slots=True)
class Instrument:
    instrument_id: str
    base_asset: str
    quote_asset: str
    price_increment: Decimal
    quantity_increment: Decimal

    @classmethod
    def from_wire(cls, raw: dict[str, Any]) -> Instrument:
        return cls(
            raw["instrument_id"],
            raw["base_asset"],
            raw["quote_asset"],
            Decimal(raw["price_increment"]),
            Decimal(raw["quantity_increment"]),
        )

    def align_price(self, price: Decimal, side: Side) -> Decimal:
        """Round to the tick away from the spread: buys down, sells up."""
        rounding = ROUND_FLOOR if side is Side.BUY else ROUND_CEILING
        ticks = (price / self.price_increment).to_integral_value(rounding)
        return ticks * self.price_increment

    def align_quantity(self, quantity: Decimal) -> Decimal:
        """Round down to a whole number of lots."""
        lots = (quantity / self.quantity_increment).to_integral_value(ROUND_FLOOR)
        return lots * self.quantity_increment

    def is_aligned(self, price: Decimal, quantity: Decimal) -> bool:
        return (
            price.is_finite()
            and quantity.is_finite()
            and price > 0
            and quantity > 0
            and price % self.price_increment == 0
            and quantity % self.quantity_increment == 0
        )


@dataclass(frozen=True, slots=True)
class BookLevel:
    price: Decimal
    quantity: Decimal


@dataclass(frozen=True, slots=True)
class Trade:
    """A public execution; ``side`` is the resting (maker) order's side."""

    trade_id: str
    price: Decimal
    quantity: Decimal
    side: Side
    executed_at: datetime
    maker_order_id: str
    taker_order_id: str

    @property
    def aggressor_side(self) -> Side:
        """The side of the incoming order that caused the trade."""
        return self.side.opposite

    @classmethod
    def from_wire(cls, raw: dict[str, Any]) -> Trade:
        return cls(
            raw["trade_id"],
            Decimal(raw["price"]),
            Decimal(raw["quantity"]),
            Side(raw["side"]),
            datetime.fromisoformat(raw["executed_at"]),
            raw["maker_order_id"],
            raw["taker_order_id"],
        )


@dataclass(frozen=True, slots=True)
class Order:
    """One of the bot's own orders, as of ``commit_version``."""

    order_id: str
    client_order_id: str | None
    side: Side
    limit_price: Decimal
    quantity: Decimal
    filled_quantity: Decimal
    remaining_quantity: Decimal
    cancelled_quantity: Decimal
    prevented_quantity: Decimal
    status: OrderStatus
    time_in_force: TimeInForce
    accepted_at: datetime
    commit_version: int

    @property
    def is_open(self) -> bool:
        return self.status in (OrderStatus.OPEN, OrderStatus.PARTIALLY_FILLED)

    @classmethod
    def from_wire(cls, raw: dict[str, Any]) -> Order:
        return cls(
            raw["order_id"],
            raw.get("client_order_id"),
            Side(raw["side"]),
            Decimal(raw["limit_price"]),
            Decimal(raw["quantity"]),
            Decimal(raw["filled_quantity"]),
            Decimal(raw["remaining_quantity"]),
            Decimal(raw.get("cancelled_quantity", "0")),
            Decimal(raw.get("prevented_quantity", "0")),
            OrderStatus(raw["status"]),
            TimeInForce(raw.get("time_in_force", "GTC")),
            datetime.fromisoformat(raw["accepted_at"]),
            int(raw.get("commit_version", 0)),
        )


@dataclass(frozen=True, slots=True)
class Fill:
    """One execution of the bot's own order."""

    fill_id: str
    trade_id: str
    order_id: str
    side: Side
    price: Decimal
    quantity: Decimal
    liquidity: Liquidity
    executed_at: datetime
    commit_version: int

    @classmethod
    def from_wire(cls, raw: dict[str, Any]) -> Fill:
        return cls(
            raw["fill_id"],
            raw["trade_id"],
            raw["order_id"],
            Side(raw["side"]),
            Decimal(raw["price"]),
            Decimal(raw["quantity"]),
            Liquidity(raw["liquidity"]),
            datetime.fromisoformat(raw["executed_at"]),
            int(raw.get("commit_version", 0)),
        )


@dataclass(frozen=True, slots=True)
class Balances:
    """Account totals (reserved included) in the quote and base asset."""

    cash: Decimal
    position: Decimal
