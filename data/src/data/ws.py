import asyncio
import json
import logging
from collections.abc import AsyncIterator
from typing import Self

import websockets
from websockets.exceptions import ConnectionClosedError

from data.config import PING_EVERY, WS_URL, WebSocketSubConfig

logger = logging.getLogger(__name__)


class HyperliquidClient:
    """One or more subscriptions over one connection; use as ``async with``."""

    def __init__(self, *socket_configs: WebSocketSubConfig):
        if not socket_configs:
            raise ValueError("HyperliquidClient needs at least one subscription")
        self.socket_configs = socket_configs
        self.ws: websockets.ClientConnection | None = None
        self.ping_task: asyncio.Task | None = None

    async def __aenter__(self) -> Self:
        logger.info("connecting to %s", WS_URL)
        self.ws = await websockets.connect(WS_URL, max_size=None)
        logger.info("connected to %s", WS_URL)
        try:
            await self.subscribe()
        except BaseException as exc:
            logger.error("subscribe failed (%r); closing connection", exc)
            await self.finalize()
            raise
        return self

    async def __aexit__(self, *exc_info) -> None:
        await self.finalize()

    async def ping(self):
        try:
            while True:
                await asyncio.sleep(PING_EVERY)
                await self.ws.send(json.dumps({"method": "ping"}))
                logger.debug("ping sent")
        except asyncio.CancelledError:
            logger.debug("ping loop stopped")
            raise
        except Exception:
            logger.exception("ping loop died; no more keepalive pings will be sent")
            raise

    async def finalize(self):
        if self.ping_task is not None:
            self.ping_task.cancel()
            self.ping_task = None
        if self.ws is not None:
            logger.info("closing connection")
            await self.ws.close()
            logger.info(
                "connection closed (code=%s reason=%r)",
                self.ws.close_code,
                self.ws.close_reason,
            )
            self.ws = None

    async def subscribe(self):
        for socket_config in self.socket_configs:
            request = json.dumps(
                {"method": "subscribe", "subscription": socket_config.to_payload()}
            )
            logger.info("subscribing: %s", request)
            await self.ws.send(request)
        self.ping_task = asyncio.create_task(self.ping())
        logger.debug("ping loop started (every %ss)", PING_EVERY)

    def __aiter__(self) -> AsyncIterator[str | bytes]:
        if self.ws is None:
            raise RuntimeError("HyperliquidClient is not connected; use 'async with'")
        return self._receive(self.ws)

    async def _receive(
        self, ws: websockets.ClientConnection
    ) -> AsyncIterator[str | bytes]:
        """Yield messages from ``ws``, logging traffic and how the stream ended."""
        received = 0
        try:
            async for msg in ws:
                received += 1
                logger.debug("recv #%d len=%d: %.200s", received, len(msg), msg)
                yield msg
        except ConnectionClosedError as exc:
            logger.error("connection lost after %d messages: %s", received, exc)
            raise
        logger.info(
            "connection closed cleanly after %d messages (code=%s reason=%r)",
            received,
            ws.close_code,
            ws.close_reason,
        )
