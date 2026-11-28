"""Hyperliquid messages become Redis records, through reconnects."""

import asyncio
import json

import fakeredis
import msgspec

from data.streams import OrderBookDeltaStream, TradesStream, base

TIME = 1_764_324_000_000
decode = msgspec.msgpack.Decoder().decode


def l2_snapshot() -> str:
    levels = [[{"px": "100", "sz": "1", "n": 1}], [{"px": "101", "sz": "3", "n": 1}]]
    snapshot = {"coin": "BTC", "time": TIME, "levels": levels}
    return json.dumps({"channel": "l2", "data": {"s": snapshot}})


def l2_diff() -> str:
    # The bid grows to 3 and a second ask level appears.
    diff = {"t": TIME + 500, "l": [[{"p": "100", "s": "3"}], [{"p": "102", "s": "1"}]]}
    return json.dumps({"channel": "l2", "data": {"u": {**diff, "r": [[], []]}}})


def trades() -> str:
    trade = {
        "coin": "BTC",
        "side": "B",
        "px": "100.5",
        "sz": "0.2",
        "hash": "0x1",
        "tid": 7,
        "time": TIME,
        "users": ["a", "b"],
    }
    return json.dumps({"channel": "trades", "data": [trade]})


def fake_hyperliquid(messages: list[str]):
    """A client class whose first connection fails, then serves ``messages``."""

    class FakeHyperliquid:
        connections = 0

        def __init__(self, *configs) -> None:
            pass

        async def __aenter__(self):
            FakeHyperliquid.connections += 1
            if FakeHyperliquid.connections == 1:
                raise OSError("connection refused")
            return self

        async def __aexit__(self, *exc_info) -> None:
            pass

        def __aiter__(self):
            return self._messages()

        async def _messages(self):
            for message in messages:
                yield message

    return FakeHyperliquid


def run_until(stream, count: int, monkeypatch, messages: list[str]):
    client = fake_hyperliquid(messages)
    monkeypatch.setattr(base, "HyperliquidClient", client)
    monkeypatch.setattr(base, "RECONNECT_DELAY", 0)

    async def main():
        stream.redis = fakeredis.FakeAsyncRedis()
        runner = asyncio.create_task(stream.run())
        try:
            async with asyncio.timeout(5):
                while await stream.redis.xlen(stream.STREAM_KEY) < count:
                    await asyncio.sleep(0.01)
        finally:
            runner.cancel()
        return [
            decode(f[b"data"]) for _, f in await stream.redis.xrange(stream.STREAM_KEY)
        ]

    return asyncio.run(main()), client.connections


def test_the_rebuilt_book_is_written_per_update_after_a_reconnect(monkeypatch):
    books, connections = run_until(
        OrderBookDeltaStream(), 2, monkeypatch, [l2_snapshot(), l2_diff()]
    )
    assert connections >= 2
    assert books[0] == {
        "coin": "BTC",
        "time": TIME,
        "bids": {"100": "1"},
        "asks": {"101": "3"},
    }
    assert books[1]["bids"] == {"100": "3"}
    assert list(books[1]["asks"]) == ["101", "102"]  # best price first


def test_trades_keep_only_the_public_fields(monkeypatch):
    records, _ = run_until(TradesStream(), 1, monkeypatch, [trades()])
    # The fake replays its messages on every reconnect; the first record counts.
    assert records[:1] == [
        {"side": "B", "px": "100.5", "sz": "0.2", "hash": "0x1", "tid": 7, "time": TIME}
    ]
