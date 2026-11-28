"""Session settings: where to connect, what to trade, and operator policy.

Credentials are not settings; a session gets them from a ``CredentialProvider``.
"""

import os
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class SessionConfig:
    exchange_url: str  # REST base: http://exchange:8000 or https://host/exchange
    instrument_id: str | None = None  # checked against the exchange when set
    #: Identifies the session in logs, e.g. the bot run ID.
    name: str = "session"
    request_timeout: float = 10.0
    #: Pace REST requests (orders, cancels, lookups); None disables pacing.
    max_requests_per_second: float | None = 20.0
    #: Cancel every open order when the session stops.
    cancel_on_exit: bool = True

    @property
    def ws_url(self) -> str:
        return ws_url(self.exchange_url)

    @classmethod
    def from_env(cls) -> SessionConfig:
        """EXCHANGE_URL and optional INSTRUMENT_ID, for a single session."""
        return cls(exchange_url_from_env(), os.environ.get("INSTRUMENT_ID") or None)


def ws_url(exchange_url: str) -> str:
    base = exchange_url.rstrip("/")
    if base.startswith("https://"):
        return "wss://" + base.removeprefix("https://") + "/ws"
    if base.startswith("http://"):
        return "ws://" + base.removeprefix("http://") + "/ws"
    raise ValueError("EXCHANGE_URL must start with http:// or https://")


def exchange_url_from_env() -> str:
    url = os.environ.get("EXCHANGE_URL")
    if not url:
        raise ValueError("EXCHANGE_URL is not set")
    ws_url(url)  # validate the scheme now, not on first connect
    return url
