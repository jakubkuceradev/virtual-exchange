from dataclasses import dataclass
from enum import StrEnum
import os

COIN = "BTC"


WS_URL = "wss://api.hyperliquid.xyz/ws"
PING_EVERY = 30          # seconds; the server drops idle connections
RECONNECT_DELAY = 2      # seconds, doubles up to 30 on repeated failures

R_SOCKET = os.path.expanduser(os.getenv("R_SOCKET", "/sockets/redis.sock"))

LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
LOG_STATS_EVERY = 60     # seconds between throughput summaries at INFO

class SubscribeType(StrEnum):
    TRADES = "trades"
    L2BOOK = "l2Book"   # snapshots
    L2     = "l2"       # first message is snapshot, then deltas only

@dataclass
class WebSocketSubConfig:
    type: SubscribeType
    coin: str
    fast: bool | None = None

    def to_payload(self):
        # l2 names the coin "c"; the server rejects "coin" for it
        coin_key = "c" if self.type == SubscribeType.L2 else "coin"
        base_payload = {
            "type": self.type,
            coin_key: self.coin
        }
        if self.fast is not None:
            base_payload["fast"] = self.fast
        return base_payload
