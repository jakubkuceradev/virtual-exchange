"""The boundary between a session and strategy code.

A session only talks to a ``StrategyHost``. ``SubprocessHost`` runs the strategy
in its own worker process (what the engine uses); ``InProcessHost`` calls a
strategy object directly (trusted code: ``bot-runner run``, tests, and inside
each worker).
"""

from typing import Protocol

from bot_runner.host.events import Event
from bot_runner.strategy.actions import Action
from bot_runner.strategy.context import Context


class HostError(Exception):
    """The host can no longer run its strategy (worker crashed, timed out or
    broke the protocol); the session using it must stop."""


class StrategyHost(Protocol):
    @property
    def timer_interval(self) -> float | None:
        """Seconds between timer events the strategy asked for; None for none."""
        ...

    async def call(self, event: Event, ctx: Context) -> list[Action]:
        """Run the strategy's callback for ``event`` and return its actions.

        A callback that raises is logged and gives no actions. ``Rejected``
        events always give no actions. Raises ``HostError`` when the host itself
        can no longer run the strategy; the session then stops.
        """
        ...
