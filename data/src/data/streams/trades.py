from data.config import SubscribeType
from data.streams.base import BaseStream

TRADE_FIELDS = ("side", "px", "sz", "hash", "tid", "time")


class TradesStream(BaseStream):
    """Hyperliquid trades -> one Redis stream entry per trade."""

    SUBSCRIBE_TYPE = SubscribeType.TRADES
    STREAM_KEY = "hyperliquid_trades"

    def process(self, data: list[dict]) -> list[dict]:
        # trades arrive in batches; one entry per trade simulates a live stream
        return [{field: trade[field] for field in TRADE_FIELDS} for trade in data]
