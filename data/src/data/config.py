from dataclasses import dataclass
from enum import StrEnum

COIN = "BTC"


WS_URL = "wss://api.hyperliquid.xyz/ws"
PING_EVERY = 30          # seconds; the server drops idle connections
RECONNECT_DELAY = 2      # seconds, doubles up to 30 on repeated failures

class SubscribeType(StrEnum):
    TRADES = "trades"
    L2BOOK = "l2Book"

@dataclass
class WebSocketSubConfig:
    type: SubscribeType
    coin: str
    fast: bool | None = None

    def to_payload(self):
        base_payload = {
            "type": self.type,
            "coin": self.coin
        }
        if self.fast is not None:
            base_payload["fast"] = self.fast
        return base_payload
