"""Own spot balances and reservations per asset, in exact integer units."""

from collections.abc import Iterable, Mapping

from virtual_exchange.amounts import Amounts, units
from virtual_exchange.types import OrderSide, OrderSnapshot
from virtual_exchange.types.matching import Execution


class InsufficientFunds(ValueError):
    """Reject an order without enough unreserved assets."""


class Ledger:
    """Totals and holds per account and asset, each in its asset's unit.

    Unlimited accounts keep the same holds and settlement but are never
    limited by funds, so their balances and available amounts may go negative.
    """

    def __init__(
        self,
        allocations: Mapping[str, Mapping[str, int]],
        unlimited: frozenset[str] = frozenset(),
    ) -> None:
        self.total = {account: dict(assets) for account, assets in allocations.items()}
        self.held: dict[str, dict[str, int]] = {account: {} for account in allocations}
        self.unlimited = unlimited

    def fork(self) -> Ledger:
        candidate = Ledger(self.total, self.unlimited)
        candidate.held = {account: dict(held) for account, held in self.held.items()}
        return candidate

    @staticmethod
    def _cost(
        amounts: Amounts, side: OrderSide, ticks: int, lots: int
    ) -> tuple[str, int]:
        """What an order holds: the quote asset to buy, the base asset to sell."""
        if side == OrderSide.BUY:
            return amounts.instrument.quote_asset, amounts.cash_units(ticks, lots)
        return amounts.instrument.base_asset, amounts.base_units(lots)

    def reserve(
        self, account: str, amounts: Amounts, side: OrderSide, ticks: int, lots: int
    ) -> None:
        asset, cost = self._cost(amounts, side, ticks, lots)
        total = self.total[account].get(asset, 0)
        held = self.held[account].get(asset, 0)
        if account not in self.unlimited and total - held < cost:
            raise InsufficientFunds("insufficient_funds")
        self.held[account][asset] = held + cost

    def settle(
        self,
        execution: Execution,
        maker: OrderSnapshot,
        taker: OrderSnapshot,
        amounts: Amounts,
    ) -> None:
        buyer, seller = (
            (maker, taker) if maker.side == OrderSide.BUY else (taker, maker)
        )
        instrument = amounts.instrument
        lots = units(execution.quantity, instrument.quantity_increment)
        cash = amounts.cash_units(
            units(execution.price, instrument.price_increment), lots
        )
        base = amounts.base_units(lots)
        for account, cash_change, base_change in (
            (buyer.account_id, -cash, base),
            (seller.account_id, cash, -base),
        ):
            balances = self.total[account]
            quote_asset, base_asset = instrument.quote_asset, instrument.base_asset
            balances[quote_asset] = balances.get(quote_asset, 0) + cash_change
            balances[base_asset] = balances.get(base_asset, 0) + base_change

    def reconcile(
        self, open_orders: Iterable[OrderSnapshot], markets: Mapping[str, Amounts]
    ) -> None:
        # Holds are derived, not verified: open-order remainders are authoritative,
        # which releases execution savings and all removed quantities and leaves
        # exactly the holds resting orders require. The pass then rejects any
        # candidate whose balances or holds would be negative or overcommitted.
        held: dict[str, dict[str, int]] = {account: {} for account in self.total}
        for order in open_orders:
            amounts = markets[order.instrument_id]
            instrument = amounts.instrument
            lots = units(order.remaining_quantity, instrument.quantity_increment)
            ticks = units(order.limit_price, instrument.price_increment)
            asset, cost = self._cost(amounts, order.side, ticks, lots)
            holds = held[order.account_id]
            holds[asset] = holds.get(asset, 0) + cost
        for account, balances in self.total.items():
            holds = held[account]
            for asset in balances.keys() | holds.keys():
                total, hold = balances.get(asset, 0), holds.get(asset, 0)
                bounded = [hold]
                if account not in self.unlimited:
                    bounded += [total, total - hold]
                if min(bounded) < 0:
                    raise RuntimeError("inconsistent ledger candidate")
        self.held = held
