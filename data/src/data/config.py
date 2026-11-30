"""Settings from the environment, and Hyperliquid protocol constants."""

import os
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from redis.asyncio import Redis

COIN = os.getenv("DATA_COIN", "BTC")

WS_URL = "wss://api.hyperliquid.xyz/ws"
PING_EVERY = 30  # seconds; the server drops idle connections
RECONNECT_DELAY = 2  # seconds, doubles up to MAX_RECONNECT_DELAY on repeated failures
MAX_RECONNECT_DELAY = 30

REDIS_URL = os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0")
#: A file holding the Redis password; files, unlike environment variables,
#: are not readable through ``/proc/<pid>/environ``.
REDIS_PASSWORD_FILE = os.getenv("REDIS_PASSWORD_FILE")
#: Roughly how many entries each Redis stream keeps.
STREAM_MAXLEN = 10_000
#: Seconds between two trades written to Redis: Hyperliquid sends trades in
#: batches, and spacing them out reads like a continuous tape.
TRADE_SPACING = 0.2
#: Trades waiting to be written, at most (10 s at TRADE_SPACING); when a burst
#: overflows it, the oldest are dropped so the tape never falls far behind.
TRADE_BACKLOG = 50
#: Touched after every record written, for the container health check.
HEARTBEAT_FILE = os.getenv("DATA_HEARTBEAT_FILE")

LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
LOG_STATS_EVERY = 60  # seconds between throughput summaries at INFO


def redis_client() -> Redis:
    password = None
    if REDIS_PASSWORD_FILE:
        password = Path(REDIS_PASSWORD_FILE).read_text(encoding="utf-8").strip()
        if not password:
            raise ValueError("REDIS_PASSWORD_FILE is empty")
    return Redis.from_url(REDIS_URL, password=password)


class SubscribeType(StrEnum):
    TRADES = "trades"
    L2BOOK = "l2Book"  # snapshots
    L2 = "l2"  # first message is snapshot, then deltas only


@dataclass
class WebSocketSubConfig:
    type: SubscribeType
    coin: str
    fast: bool | None = None

    def to_payload(self):
        # l2 names the coin "c"; the server rejects "coin" for it
        coin_key = "c" if self.type == SubscribeType.L2 else "coin"
        base_payload = {"type": self.type, coin_key: self.coin}
        if self.fast is not None:
            base_payload["fast"] = self.fast
        return base_payload
