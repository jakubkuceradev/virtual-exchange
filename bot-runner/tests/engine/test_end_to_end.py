"""The whole path: a Redis command starts a bot whose worker trades on the
fake exchange; a stop command stops it and cancels its open orders."""

import asyncio
import json

import fakeredis
import httpx2
from fake_exchange import FakeExchange, order
from websockets.asyncio.server import serve

from bot_runner.engine import Engine, EngineConfig, RedisCommands, RedisStatus
from bot_runner.session import StaticToken

KEY = "bot-runner:e2e:commands"
STRATEGY = """
from decimal import Decimal
from bot_runner.strategy import BaseStrategy, Place, Side


class Bidder(BaseStrategy):
    def on_start(self, ctx):
        price = ctx.instrument.align_price(ctx.book.mid - Decimal("0.5"), Side.BUY)
        return Place(Side.BUY, price, ctx.instrument.quantity_increment)

    def on_ob_change(self, book, ctx):
        return None

    def on_trade(self, trade, ctx):
        return None

    def on_order(self, order, ctx):
        return None
"""


async def until(predicate, timeout=10.0):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.02)


def test_a_redis_command_runs_a_bot_in_a_worker_against_the_exchange():
    fake = FakeExchange()
    fake.orders = [order("o1")]  # what the account snapshot reports as open
    tokens = []

    def credentials(command):
        tokens.append(command.account_id)
        return StaticToken("bot-token")

    async def scenario():
        redis = fakeredis.FakeAsyncRedis()
        start = {
            "type": "start",
            "bot_run_id": "run-1",
            "account_id": "acct-1",
            "strategy": {"id": "s1", "name": "Bidder", "source": STRATEGY},
        }
        await redis.xadd(KEY, {"command": json.dumps(start)})
        async with serve(fake.ws, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            config = EngineConfig(
                f"http://127.0.0.1:{port}",
                "redis://unused",
                max_requests_per_second=None,
            )
            engine = Engine(
                config,
                RedisCommands(redis, KEY, block_ms=50),
                credentials=credentials,
                status=RedisStatus(redis, config.status_key),
                transport=httpx2.MockTransport(fake.handle),
            )
            runner = asyncio.create_task(engine.run_async())
            try:
                # The backend learns the bot is up from the status stream.
                await until_states(redis, ["running"])
                # Book mid is 100: the worker's strategy bid 99.5 in on_start,
                # which ran before "running" was reported.
                assert fake.posts[0]["price"] == "99.5"
                assert fake.posts[0]["quantity"] == "0.1"
                assert set(engine.running) == {"run-1"}
                stop = {"type": "stop", "bot_run_id": "run-1"}
                await redis.xadd(KEY, {"command": json.dumps(stop)})
                await until_states(redis, ["running", "stopped"])
            finally:
                engine.stop()
                await asyncio.wait_for(runner, 10)
            return await states(redis), await status_entries(redis)

    final, entries = asyncio.run(scenario())
    assert final == ["running", "stopped"]
    assert {e["bot_run_id"] for e in entries} == {"run-1"}
    assert all(e["engine_id"] == "default" and e["at"] for e in entries)
    assert tokens == ["acct-1"]
    assert len(fake.posts) == 1
    assert fake.deletes == ["o1"]  # cancel-on-exit when the bot stopped


async def status_entries(redis):
    return [
        json.loads(fields[b"status"])
        for _, fields in await redis.xrange("bot-runner:status")
    ]


async def states(redis):
    return [entry["state"] for entry in await status_entries(redis)]


async def until_states(redis, expected, timeout=10.0):
    async with asyncio.timeout(timeout):
        while await states(redis) != expected:
            await asyncio.sleep(0.02)
