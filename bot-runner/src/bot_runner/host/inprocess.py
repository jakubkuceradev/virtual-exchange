"""Run a strategy object in the caller's own process.

For trusted strategies only (``bot-runner run``, tests): the strategy shares the
caller's memory and environment, so this is no isolation boundary. The engine
never uses it directly; its workers use it, inside their own process.
"""

import logging

from bot_runner.host.events import (
    BookChanged,
    Event,
    Filled,
    OrderChanged,
    Rejected,
    Started,
    TimerFired,
    TradeHappened,
)
from bot_runner.strategy.abc_strategy import BaseStrategy
from bot_runner.strategy.actions import Action, normalize
from bot_runner.strategy.context import Context


class InProcessHost:
    def __init__(self, strategy: BaseStrategy) -> None:
        self.strategy = strategy
        self.logger = logging.getLogger("bot_runner.host")

    @property
    def timer_interval(self) -> float | None:
        return self.strategy.timer_interval

    async def call(self, event: Event, ctx: Context) -> list[Action]:
        return self.dispatch(event, ctx)

    def dispatch(self, event: Event, ctx: Context) -> list[Action]:
        """Run the callback for ``event``; a failing callback gives no actions."""
        strategy = self.strategy
        try:
            match event:
                case Started():
                    result = strategy.on_start(ctx)
                case BookChanged():
                    result = strategy.on_ob_change(ctx.book, ctx)
                case TradeHappened(trade=trade):
                    result = strategy.on_trade(trade, ctx)
                case OrderChanged(order=order):
                    result = strategy.on_order(order, ctx)
                case Filled(fill=fill):
                    result = strategy.on_fill(fill, ctx)
                case TimerFired():
                    result = strategy.on_timer(ctx)
                case Rejected(action=action, error=error):
                    strategy.on_reject(action, error, ctx)
                    return []
                case _:
                    raise TypeError(f"unknown event {event!r}")
            return normalize(result)
        except Exception:
            self.logger.exception(
                "strategy failed on %s; no actions taken", type(event).__name__
            )
            return []
