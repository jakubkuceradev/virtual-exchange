"""Hyperliquid messages become Redis records, through reconnects."""

import asyncio
import itertools
import json
import time

import fakeredis
import msgspec
import pytest

from data.streams import OrderBookDeltaStream, TradesStream, base
from data.streams import trades as trades_module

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


def trade(tid: int = 7) -> dict:
    return {
        "coin": "BTC",
        "side": "B",
        "px": "100.5",
        "sz": "0.2",
        "hash": "0x1",
        "tid": tid,
        "time": TIME,
        "users": ["a", "b"],
    }


def trades(*tids: int) -> str:
    batch = [trade(tid) for tid in tids or (7,)]
    return json.dumps({"channel": "trades", "data": batch})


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


def test_trades_of_one_batch_are_written_apart(monkeypatch):
    stream = TradesStream()
    written: list[tuple[int, float]] = []

    async def record(self, records):
        written.extend((r["tid"], time.monotonic()) for r in records)

    monkeypatch.setattr(base.BaseStream, "sink", record)

    async def main():
        await stream.sink(stream.process(json.loads(trades(1, 2, 3))["data"]))
        async with asyncio.timeout(5):
            while len(written) < 3:
                await asyncio.sleep(0.01)

    asyncio.run(main())
    assert [tid for tid, _ in written] == [1, 2, 3]
    gaps = [b - a for (_, a), (_, b) in itertools.pairwise(written)]
    assert all(gap >= 0.18 for gap in gaps), gaps


def test_a_full_trade_backlog_drops_the_oldest(monkeypatch):
    monkeypatch.setattr(trades_module, "TRADE_BACKLOG", 3)
    stream = TradesStream()

    async def stalled_writer():
        await asyncio.Event().wait()  # Redis never takes a trade

    monkeypatch.setattr(stream, "_write", stalled_writer)
    asyncio.run(stream.sink([{"tid": n} for n in range(5)]))
    assert [t["tid"] for t in stream.backlog] == [2, 3, 4]
    assert stream.dropped == 2


def test_orderbook_reset_clears_state_and_handles_compressed_diffs_and_resync():
    import base64
    import zlib

    stream = OrderBookDeltaStream()
    snapshot = json.loads(l2_snapshot())["data"]
    stream.process(snapshot)
    assert stream.book is not None

    # Reconnect reset clears per-connection state; a diff before snapshot fails.
    stream.reset()
    assert stream.book is None
    assert not stream.history
    with pytest.raises(RuntimeError, match="before the l2 snapshot"):
        stream.process(json.loads(l2_diff())["data"])

    # Compressed raw-DEFLATE diff with removal ("r") and update ("l").
    stream.process(snapshot)
    raw_diff = json.dumps(
        {
            "t": TIME + 100,
            "l": [[{"p": "100", "s": "2"}], [{"p": "102", "s": "5"}]],
            "r": [[], [0]],
        }
    ).encode()
    compressor = zlib.compressobj(wbits=-15)
    compressed = compressor.compress(raw_diff) + compressor.flush()
    records = stream.process({"c": base64.b64encode(compressed).decode()})
    assert records[0]["bids"] == {"100": "2"}
    assert records[0]["asks"] == {"102": "5"}

    # Mismatched l2Book at TIME triggers resync and replays the diff at TIME + 100.
    resync = stream.process_extra(
        "l2Book",
        {
            "time": TIME,
            "levels": [
                [{"px": "100", "sz": "9"}],
                [{"px": "101", "sz": "3"}],
            ],
        },
    )
    assert stream.resyncs == 1
    assert len(resync) == 1
    assert resync[0]["bids"] == {"100": "2"}
    assert resync[0]["asks"] == {"102": "5"}


def test_backoff_doubles_when_sink_fails_immediately(monkeypatch):
    sleeps: list[float] = []

    class StopLoop(BaseException):
        pass

    async def fake_sleep(delay):
        sleeps.append(delay)
        if len(sleeps) >= 3:
            raise StopLoop

    async def failing_sink(self, records):
        raise RuntimeError("redis down")

    class OneMsgClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def __aiter__(self):
            return self

        async def __anext__(self):
            return l2_snapshot()

    monkeypatch.setattr(base, "HyperliquidClient", OneMsgClient)
    monkeypatch.setattr(base.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(base.BaseStream, "sink", failing_sink)
    monkeypatch.setattr(base, "RECONNECT_DELAY", 2)
    monkeypatch.setattr(base, "MAX_RECONNECT_DELAY", 30)

    with pytest.raises(StopLoop):
        asyncio.run(OrderBookDeltaStream().run())
    assert sleeps == [2, 4, 8]
