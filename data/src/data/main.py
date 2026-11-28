"""Run the Hyperliquid streams into Redis until stopped: the rebuilt 20-level
book (``hyperliquid_ob_snapshot_fast``) and trades (``hyperliquid_trades``)."""

import asyncio
import contextlib

from data.log import setup_logging
from data.streams import OrderBookDeltaStream, TradesStream


async def run() -> None:
    await asyncio.gather(OrderBookDeltaStream().run(), TradesStream().run())


def main() -> None:
    setup_logging()
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(run())
