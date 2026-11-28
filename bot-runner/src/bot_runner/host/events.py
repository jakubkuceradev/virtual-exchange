"""What the engine asks a strategy host to handle; one event per callback."""

from dataclasses import dataclass

from bot_runner.strategy.actions import Action
from bot_runner.strategy.types import Fill, Order, Trade


@dataclass(frozen=True, slots=True)
class Started:
    pass


@dataclass(frozen=True, slots=True)
class BookChanged:
    pass  # the book itself is in the context


@dataclass(frozen=True, slots=True)
class TradeHappened:
    trade: Trade


@dataclass(frozen=True, slots=True)
class OrderChanged:
    order: Order


@dataclass(frozen=True, slots=True)
class Filled:
    fill: Fill


@dataclass(frozen=True, slots=True)
class TimerFired:
    pass


@dataclass(frozen=True, slots=True)
class Rejected:
    action: Action
    error: str


type Event = (
    Started
    | BookChanged
    | TradeHappened
    | OrderChanged
    | Filled
    | TimerFired
    | Rejected
)
