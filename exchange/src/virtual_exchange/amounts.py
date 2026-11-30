"""Exact integer conversion shared by matching and funded trading."""

import math
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal

from virtual_exchange.types import Instrument, OrderSide

# Bound digits and scale before integer conversion so hostile exponents or very
# long coefficients cannot make exact arithmetic allocate huge integers.
MAX_DIGITS = 38


class OrderRejected(ValueError):
    """Reject invalid input or an unavailable order operation."""


def coefficient(value: Decimal) -> tuple[int, int]:
    parts = value.as_tuple()
    if len(parts.digits) > MAX_DIGITS:
        raise OrderRejected("value has too many significant digits")
    result = 0
    for digit in parts.digits:
        result = result * 10 + digit
    return result, int(parts.exponent)


def positive_decimal(value: object, name: str) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite() or value <= 0:
        raise OrderRejected(f"{name} must be a finite positive Decimal")
    return value


def units(value: Decimal, increment: Decimal) -> int:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise OrderRejected("value must be a finite Decimal")
    amount, exponent = coefficient(value)
    step, step_exponent = coefficient(increment)
    difference = exponent - step_exponent
    if difference > MAX_DIGITS:
        raise OrderRejected("value is outside the supported range")
    if difference < -MAX_DIGITS:
        # A nonzero coefficient below 10**MAX_DIGITS cannot be a multiple of the
        # increment scaled by more than MAX_DIGITS decimal places.
        if amount:
            raise OrderRejected("value must align with the configured increment")
        return 0
    result, remainder = divmod(
        amount * 10 ** max(difference, 0), step * 10 ** max(-difference, 0)
    )
    if remainder:
        raise OrderRejected("value must align with the configured increment")
    return -result if value < 0 else result


def decimal(units: int, increment: Decimal) -> Decimal:
    step, exponent = coefficient(increment)
    digits = Decimal(abs(units) * step).as_tuple().digits
    return Decimal((int(units < 0), digits, exponent))


def common_increment(increments: Iterable[Decimal]) -> Decimal:
    """The largest increment that each given increment is a whole multiple of."""
    values = [coefficient(positive_decimal(i, "increment")) for i in increments]
    exponent = min(e for _, e in values)
    divisor = 0
    for value, value_exponent in values:
        divisor = math.gcd(divisor, value * 10 ** (value_exponent - exponent))
    return decimal(divisor, Decimal((0, (1,), exponent)))


def asset_units(instruments: Iterable[Instrument]) -> dict[str, Decimal]:
    """Each asset's integer unit across every instrument that trades it.

    Every quantity of a base asset and every cash amount (price times
    quantity) of a quote asset is then a whole number of that asset's unit, so
    balances shared by several instruments stay exact integers.
    """
    increments: dict[str, list[Decimal]] = {}
    for instrument in instruments:
        amounts = Amounts(instrument)
        increments.setdefault(instrument.base_asset, []).append(
            instrument.quantity_increment
        )
        increments.setdefault(instrument.quote_asset, []).append(amounts.cash_increment)
    return {asset: common_increment(steps) for asset, steps in increments.items()}


@dataclass(frozen=True, slots=True)
class Amounts:
    """Own an instrument's exact price, inventory, and cash units.

    base_unit and quote_unit are the assets' integer units in the ledger
    (``asset_units``); they default to this instrument's own increments.
    """

    instrument: Instrument
    base_unit: Decimal | None = None
    quote_unit: Decimal | None = None

    def __post_init__(self) -> None:
        positive_decimal(self.instrument.price_increment, "price_increment")
        positive_decimal(self.instrument.quantity_increment, "quantity_increment")
        if any(
            not isinstance(v, str) or not v
            for v in (
                self.instrument.instrument_id,
                self.instrument.base_asset,
                self.instrument.quote_asset,
            )
        ):
            raise OrderRejected("instrument identifiers must be nonempty strings")
        if self.instrument.base_asset == self.instrument.quote_asset:
            raise OrderRejected("instrument assets must differ")

    @property
    def cash_increment(self) -> Decimal:
        price, pe = coefficient(self.instrument.price_increment)
        lot, le = coefficient(self.instrument.quantity_increment)
        return Decimal((0, Decimal(price * lot).as_tuple().digits, pe + le))

    def order(
        self, *, side: OrderSide, price: Decimal, quantity: Decimal
    ) -> tuple[int, int]:
        if not isinstance(side, OrderSide):
            raise OrderRejected("side must be an OrderSide")
        return (
            units(positive_decimal(price, "price"), self.instrument.price_increment),
            units(
                positive_decimal(quantity, "quantity"),
                self.instrument.quantity_increment,
            ),
        )

    def cash_units(self, ticks: int, lots: int) -> int:
        """The cost of lots at a price in ticks, in the quote asset's units."""
        return (
            ticks
            * lots
            * units(self.cash_increment, self.quote_unit or self.cash_increment)
        )

    def base_units(self, lots: int) -> int:
        """A quantity in lots, in the base asset's units."""
        step = self.instrument.quantity_increment
        return lots * units(step, self.base_unit or step)


def allocation(value: Decimal, unit: Decimal) -> int:
    """A configured balance in an asset's integer units."""
    if not isinstance(value, Decimal) or not value.is_finite() or value < 0:
        raise OrderRejected("allocation must be a finite nonnegative Decimal")
    return units(value, unit)
