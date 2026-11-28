"""What strategy callbacks return; the runner executes them in order."""

from collections.abc import Iterable
from dataclasses import dataclass, field
from decimal import Decimal
from uuid import uuid4

from bot_runner.strategy.types import Side, TimeInForce


@dataclass(frozen=True, slots=True)
class Place:
    """Submit a limit order. ``client_order_id`` is generated unless given.

    Price and quantity must be aligned to the instrument's increments; see
    ``Instrument.align_price`` and ``Instrument.align_quantity``.
    """

    side: Side
    price: Decimal
    quantity: Decimal
    time_in_force: TimeInForce = TimeInForce.GTC
    client_order_id: str = field(default_factory=lambda: str(uuid4()))


@dataclass(frozen=True, slots=True)
class Cancel:
    """Cancel the unfilled remainder of one of the bot's orders."""

    order_id: str


@dataclass(frozen=True, slots=True)
class CancelAll:
    """Cancel every open order the bot knows about, including unconfirmed ones."""


type Action = Place | Cancel | CancelAll
type Actions = Action | Iterable[Action] | None


def normalize(result: Actions) -> list[Action]:
    """Accept None, one action, or any iterable of actions from a callback."""
    if result is None:
        return []
    if isinstance(result, Place | Cancel | CancelAll):
        return [result]
    actions = list(result)
    for action in actions:
        if not isinstance(action, Place | Cancel | CancelAll):
            raise TypeError(f"strategy returned {action!r}, not an action")
    return actions
