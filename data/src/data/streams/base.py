import asyncio
import logging
import time
from pathlib import Path
from typing import Any, ClassVar

import msgspec
from redis.asyncio import Redis

from data.config import (
    COIN,
    HEARTBEAT_FILE,
    LOG_STATS_EVERY,
    MAX_RECONNECT_DELAY,
    RECONNECT_DELAY,
    REDIS_URL,
    STREAM_MAXLEN,
    SubscribeType,
    WebSocketSubConfig,
    redis_client,
)
from data.ws import HyperliquidClient


class BaseStream:
    """One Hyperliquid WebSocket subscription -> one Redis stream.

    Subclasses set ``SUBSCRIBE_TYPE`` and ``STREAM_KEY`` and override only
    ``process()`` and, if needed, ``sink()``. ``run()`` owns the loop: JSON
    decoding, control messages (acks, pongs, errors), stats, and logging.

    A stream that needs other channels on the same connection (for example to
    check its own data) lists them in ``EXTRA_SUBSCRIPTIONS``; their messages
    go to ``process_extra()``.

    Each record is written as one stream entry with a single field,
    ``DATA_FIELD``, holding the msgpack-encoded record; consumers decode it
    with ``msgspec.msgpack.decode(fields[b"data"])``.

    ``self.logger`` is named after the concrete class (for example
    ``data.streams.trades.TradesStream``), so lines logged here show which
    stream emitted them. Subclasses should log through it as well.
    """

    SUBSCRIBE_TYPE: ClassVar[SubscribeType]
    FAST: ClassVar[bool] = False
    STREAM_KEY: ClassVar[str]
    DATA_FIELD: ClassVar[str] = "data"
    EXTRA_SUBSCRIPTIONS: ClassVar[tuple[SubscribeType, ...]] = ()

    def __init__(self, coin: str = COIN):
        cls = type(self)
        missing = [
            name for name in ("SUBSCRIBE_TYPE", "STREAM_KEY") if not hasattr(cls, name)
        ]
        if missing:
            raise TypeError(f"{cls.__qualname__} must define {', '.join(missing)}")

        self.coin = coin
        self.logger = logging.getLogger(f"{cls.__module__}.{cls.__qualname__}")
        # FAST applies to the main subscription only
        self.ws_configs = [
            WebSocketSubConfig(type=self.SUBSCRIBE_TYPE, coin=coin, fast=self.FAST),
            *(
                WebSocketSubConfig(type=sub_type, coin=coin)
                for sub_type in self.EXTRA_SUBSCRIPTIONS
            ),
        ]
        # one encoder/decoder per stream, reused for every message
        self.decoder = msgspec.json.Decoder()
        self.encoder = msgspec.msgpack.Encoder()
        self.redis: Redis = redis_client()
        self.received = 0  # messages on the current connection
        self.sunk = 0  # records written to Redis on the current connection

    def process(self, data: Any) -> list[dict]:
        """Turn the ``data`` of one channel message into records to sink.

        Only called for messages on this stream's channel. Records may nest;
        ``sink()`` serializes each one. Default: pass a list through, wrap a
        single object in a list.
        """
        return data if isinstance(data, list) else [data]

    def process_extra(self, channel: str, data: Any) -> list[dict]:
        """Handle a message from one of ``EXTRA_SUBSCRIPTIONS``.

        Returns records to sink, like ``process()``. Default: ignore it.
        """
        return []

    async def sink(self, records: list[dict]) -> None:
        """Append each record to ``STREAM_KEY`` in order, one entry per record."""
        for record in records:
            await self.redis.xadd(
                name=self.STREAM_KEY,
                fields={self.DATA_FIELD: self.encoder.encode(record)},
                maxlen=STREAM_MAXLEN,
                approximate=True,
            )
        if HEARTBEAT_FILE and records and getattr(self, "TOUCHES_HEARTBEAT", True):
            Path(HEARTBEAT_FILE).touch()

    def reset(self) -> None:
        """Reset per-connection state before opening a new WebSocket."""

    async def run(self) -> None:
        """Consume the subscription forever, reconnecting with backoff.

        A new connection starts with fresh snapshots, so per-connection state
        (such as a rebuilt book) starts over. Not meant to be overridden.
        """
        self.logger.info(
            "starting: coin=%s subscription=%s stream=%s redis=%s",
            self.coin,
            self.SUBSCRIBE_TYPE,
            self.STREAM_KEY,
            REDIS_URL,
        )
        delay = RECONNECT_DELAY
        while True:
            self.received = 0
            self.sunk = 0
            started = time.monotonic()
            try:
                await self._consume()
            except asyncio.CancelledError:
                self.logger.info("cancelled")
                raise
            except Exception:
                self.logger.exception("stream failed")
            if self.sunk and time.monotonic() - started >= MAX_RECONNECT_DELAY:
                delay = RECONNECT_DELAY  # the connection stayed healthy
            self.logger.warning("reconnecting in %.0f s", delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, MAX_RECONNECT_DELAY)

    async def _consume(self) -> None:
        """Run one connection until it ends, counting messages in ``received``."""
        self.reset()
        messages = records_seen = 0
        window_start = time.monotonic()
        try:
            async with HyperliquidClient(*self.ws_configs) as ws:
                async for msg in ws:
                    self.received += 1
                    messages += 1
                    records = self._records(msg)
                    if records:
                        records_seen += len(records)
                        self.logger.debug(
                            "sinking %d records into %s", len(records), self.STREAM_KEY
                        )
                        await self.sink(records)
                        self.sunk += len(records)
                    elapsed = time.monotonic() - window_start
                    if elapsed >= LOG_STATS_EVERY:
                        self.logger.info(
                            "last %.0fs: %d messages, %d records",
                            elapsed,
                            messages,
                            records_seen,
                        )
                        messages = records_seen = 0
                        window_start = time.monotonic()
        finally:
            self.logger.info("connection ended after %d messages", self.received)

    def _records(self, msg: str | bytes) -> list[dict]:
        """Decode one WS message and pass channel data to ``process()``.

        Returns ``[]`` for control messages and other channels.
        """
        try:
            payload = self.decoder.decode(msg)
            channel = payload.get("channel")
            if channel == self.SUBSCRIBE_TYPE:
                return self.process(payload["data"])
            if channel in self.EXTRA_SUBSCRIPTIONS:
                return self.process_extra(channel, payload["data"])
            self._log_control_message(channel, payload)
            return []
        except Exception:
            # run() logs the traceback once; here we keep the raw input
            self.logger.error("failed to process message: %.500r", msg)
            raise

    def _log_control_message(self, channel: Any, payload: dict) -> None:
        if channel == "pong":
            self.logger.debug("pong received")
        elif channel == "subscriptionResponse":
            self.logger.info("subscription confirmed: %s", payload.get("data"))
        elif channel == "error":
            self.logger.error("server error: %s", payload.get("data"))
        else:
            self.logger.warning("unexpected %r message: %.200r", channel, payload)
