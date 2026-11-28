"""The class a strategy author subclasses. Callbacks only: no I/O, no runtime.

Each callback receives the event and a read-only ``Context`` and returns
actions: a ``Place``, ``Cancel`` or ``CancelAll``, an iterable of them, or
None. The engine that runs the strategy executes them; the strategy never
sees the connection, the token or the order-submission mechanics.
"""

import logging
from abc import ABC, abstractmethod

from bot_runner.strategy.actions import Action, Actions
from bot_runner.strategy.book import Book
from bot_runner.strategy.context import Context
from bot_runner.strategy.types import Fill, Order, Trade


class BaseStrategy(ABC):
    #: Seconds between ``on_timer`` calls; None disables the timer.
    timer_interval: float | None = None

    @property
    def logger(self) -> logging.Logger:
        return logging.getLogger(f"strategy.{type(self).__qualname__}")

    def on_start(self, ctx: Context) -> Actions:
        """Called once, after the first full synchronisation."""
        return None

    @abstractmethod
    def on_ob_change(self, book: Book, ctx: Context) -> Actions:
        """The book changed. Coalesced: once per batch of book updates, after
        every (re)synchronisation, and when ``ctx.market_source`` switches."""

    @abstractmethod
    def on_trade(self, trade: Trade, ctx: Context) -> Actions:
        """A public trade from ``ctx.market_source``; on the exchange this
        includes the strategy's own."""

    @abstractmethod
    def on_order(self, order: Order, ctx: Context) -> Actions:
        """One of the strategy's orders changed. For a fill, ``on_order`` runs
        before ``on_fill``; ``ctx.balances`` include the fill from ``on_fill``."""

    def on_fill(self, fill: Fill, ctx: Context) -> Actions:
        """One of the strategy's orders executed."""
        return None

    def on_timer(self, ctx: Context) -> Actions:
        """Called every ``timer_interval`` seconds while connected."""
        return None

    def on_reject(self, action: Action, error: str, ctx: Context) -> None:
        """An action was refused, e.g. ``insufficient_funds``."""
        self.logger.warning("%s rejected: %s", action, error)
