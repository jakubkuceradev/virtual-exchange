import asyncio
import json
from collections.abc import AsyncIterator
from typing import Self

import websockets

from data.config import PING_EVERY, WS_URL, WebSocketSubConfig


class HyperliquidClient:
    """One subscription over one connection; use as ``async with``."""

    def __init__(self, socket_config: WebSocketSubConfig):
        self.socket_config = socket_config
        self.ws: websockets.ClientConnection | None = None
        self.ping_task: asyncio.Task | None = None

    async def __aenter__(self) -> Self:
        self.ws = await websockets.connect(WS_URL, max_size=None)
        try:
            await self.subscribe()
        except BaseException:
            await self.finalize()
            raise
        return self

    async def __aexit__(self, *exc_info) -> None:
        await self.finalize()

    async def ping(self):
        while True:
            await asyncio.sleep(PING_EVERY)
            await self.ws.send(json.dumps({"method": "ping"}))

    async def finalize(self):
        if self.ping_task is not None:
            self.ping_task.cancel()
            self.ping_task = None
        if self.ws is not None:
            await self.ws.close()
            self.ws = None

    async def subscribe(self):
        await self.ws.send(
            json.dumps({
                "method": "subscribe",
                "subscription": self.socket_config.to_payload()
            })
        )
        self.ping_task = asyncio.create_task(self.ping())

    def __aiter__(self) -> AsyncIterator[str | bytes]:
        if self.ws is None:
            raise RuntimeError("HyperliquidClient is not connected; use 'async with'")
        return self.ws.__aiter__()
