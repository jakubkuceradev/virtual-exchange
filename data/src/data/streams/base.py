import asyncio
import logging
import time
from typing import Any, ClassVar

import msgspec
from redis.asyncio import Redis

from data.config import (
    COIN,
    LOG_STATS_EVERY,
    R_SOCKET,
    SubscribeType,
    WebSocketSubConfig,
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
        self.redis = Redis(unix_socket_path=R_SOCKET)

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
            )

    async def run(self) -> None:
        """Consume the subscription until it ends; not meant to be overridden."""
        self.logger.info(
            "starting: coin=%s subscription=%s stream=%s redis=%s",
            self.coin,
            self.SUBSCRIBE_TYPE,
            self.STREAM_KEY,
            R_SOCKET,
        )
        messages = records_seen = 0
        window_start = time.monotonic()
        try:
            async with HyperliquidClient(*self.ws_configs) as ws:
                async for msg in ws:
                    messages += 1
                    records = self._records(msg)
                    if records:
                        records_seen += len(records)
                        self.logger.debug(
                            "sinking %d records into %s", len(records), self.STREAM_KEY
                        )
                        await self.sink(records)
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
        except asyncio.CancelledError:
            self.logger.info("cancelled")
            raise
        except Exception:
            self.logger.exception("crashed")
            raise
        self.logger.info("stopped: websocket stream ended")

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
