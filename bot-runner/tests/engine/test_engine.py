"""The engine: commands, worker-backed session lifecycle, Redis source."""

import asyncio
import json
import logging

import fakeredis
import pytest

from bot_runner.engine import (
    BotStatus,
    Engine,
    EngineConfig,
    InvalidCommand,
    RedisCommands,
    StartBot,
    StopBot,
    StrategySource,
    parse_command,
)
from bot_runner.engine.config import parse_latency
from bot_runner.session import CredentialError, StaticToken
from bot_runner.transport import StreamRejected

BOT = """
from bot_runner.strategy import BaseStrategy


class Helper(BaseStrategy):  # abstract: callbacks missing
    pass


class Bot(Helper):
    def on_ob_change(self, book, ctx):
        return None

    def on_trade(self, trade, ctx):
        return None

    def on_order(self, order, ctx):
        return None
"""
OTHER_BOT = BOT.replace("class Bot(", "class OtherBot(")


def source(code=BOT, strategy_id="s1"):
    return StrategySource(strategy_id, "Test bot", code)


def start(run_id, code=BOT, account="acct", instrument=None):
    return StartBot(run_id, account, source(code), instrument)


# ---- Commands ----------------------------------------------------------------


def test_commands_parse_and_malformed_ones_are_refused():
    raw = {
        "type": "start",
        "bot_run_id": "r1",
        "account_id": "a1",
        "strategy": {"id": "s1", "name": "MM", "source": BOT},
    }
    assert parse_command({"command": json.dumps(raw)}) == StartBot(
        "r1", "a1", StrategySource("s1", "MM", BOT)
    )
    assert parse_command({"command": '{"type": "stop", "bot_run_id": "r1"}'}) == (
        StopBot("r1")
    )
    for bad in (
        {},
        {"command": "not json"},
        {"command": '{"type": "pause", "bot_run_id": "r1"}'},
        {"command": '{"type": "stop", "bot_run_id": ""}'},
        {"command": json.dumps(raw | {"strategy": {"id": "s1"}})},
        {"command": json.dumps(raw | {"instrument_id": 5})},
        {"command": json.dumps(raw | {"action_latency_ms": [60, 10]})},
        {"command": json.dumps(raw | {"action_latency_ms": [10]})},
        {"command": json.dumps(raw | {"action_latency_ms": ["10", "60"]})},
    ):
        with pytest.raises(InvalidCommand):
            parse_command(bad)


def test_a_start_may_override_the_engines_action_latency():
    raw = {
        "type": "start",
        "bot_run_id": "r1",
        "account_id": "a1",
        "action_latency_ms": [10, 60],
        "strategy": {"id": "s1", "name": "MM", "source": BOT},
    }
    command = parse_command({"command": json.dumps(raw)})
    assert command.action_latency == (0.01, 0.06)
    config = EngineConfig("http://x", "redis://x", action_latency=(0.1, 1.5))
    assert config.session("r1", None, command.action_latency).action_latency == (
        0.01,
        0.06,
    )
    assert config.session("r1", None).action_latency == (0.1, 1.5)


# ---- Engine lifecycle --------------------------------------------------------
# Real worker processes; sessions are stand-ins, so no exchange is needed.


class Commands:
    """An in-memory command source: a fixed backlog, then a queue."""

    def __init__(self, backlog=()) -> None:
        self._backlog = list(backlog)
        self.queue: asyncio.Queue = asyncio.Queue()

    async def backlog(self):
        return self._backlog

    async def follow(self):
        while True:
            yield await self.queue.get()


class FakeSession:
    """Stands in for a Session: runs until stopped, or fails on request."""

    def __init__(self, command, fail_with=None) -> None:
        self.command = command
        self.fail_with = fail_with
        self.stopped = asyncio.Event()
        self.started = asyncio.Event()

    def stop(self) -> None:
        self.stopped.set()

    async def run_async(self) -> None:
        if self.fail_with is not None:
            raise self.fail_with
        self.started.set()  # as if synchronised with the exchange
        await self.stopped.wait()


class Statuses:
    """An in-memory status sink; ``fail_first`` publishes fail, like Redis down."""

    def __init__(self, fail_first=0) -> None:
        self.reports: list[BotStatus] = []
        self.fail_first = fail_first

    async def publish(self, status):
        if self.fail_first:
            self.fail_first -= 1
            raise ConnectionError("redis is down")
        self.reports.append(status)

    def of(self, run_id):
        return [s.state.value for s in self.reports if s.bot_run_id == run_id]

    def reason(self, run_id):
        return next(s.reason for s in self.reports if s.bot_run_id == run_id)


class RecordingEngine(Engine):
    def __init__(self, commands, fail=None, credentials=None, statuses=None) -> None:
        config = EngineConfig("http://x", "redis://x", engine_id="e1")
        self.statuses = statuses or Statuses()
        super().__init__(
            config,
            commands,
            credentials=credentials or (lambda command: StaticToken("t")),
            status=self.statuses,
        )
        self.created: list[FakeSession] = []
        self.hosts = []
        self.fail = fail or {}

    def create_host(self, command):
        host = super().create_host(command)
        self.hosts.append(host)
        return host

    def workers_exited(self) -> bool:
        return all(h._process.returncode is not None for h in self.hosts)

    def create_session(self, command, host, credentials):
        session = FakeSession(command, self.fail.get(command.bot_run_id))
        self.created.append(session)
        return session


async def until(predicate, timeout=5.0):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


async def with_engine(engine, scenario):
    runner = asyncio.create_task(engine.run_async())
    try:
        await scenario()
    finally:
        engine.stop()
        await asyncio.wait_for(runner, 5)


def test_backlog_keeps_the_latest_command_per_bot():
    commands = Commands(
        [start("r1"), start("r2"), StopBot("r1"), start("r3", code="x = 1\n")]
    )
    engine = RecordingEngine(commands)

    async def scenario():
        # r2's worker, then r3's, which refuses code without a strategy; the
        # engine reports that once the worker has exited.
        await until(lambda: engine.statuses.of("r3") == ["failed"])
        assert set(engine.running) == {"r2"}  # r1 stopped, r3 has no strategy
        assert [s.command.bot_run_id for s in engine.created] == ["r2"]
        assert engine.hosts[0].strategy_class == "Bot"

    asyncio.run(with_engine(engine, scenario))
    assert all(s.stopped.is_set() for s in engine.created)  # stopped on exit
    assert engine.workers_exited()
    assert engine.statuses.of("r1") == []  # its latest command was a stop
    assert engine.statuses.of("r2") == ["running", "stopped"]
    assert engine.statuses.of("r3") == ["failed"]
    assert "found none" in engine.statuses.reason("r3")
    assert {s.engine_id for s in engine.statuses.reports} == {"e1"}


def test_start_repeat_restart_and_stop():
    commands = Commands()
    engine = RecordingEngine(commands)

    async def scenario():
        commands.queue.put_nowait(start("r1"))
        await until(lambda: "r1" in engine.running)
        commands.queue.put_nowait(start("r1"))  # identical: ignored
        commands.queue.put_nowait(start("r1", code=OTHER_BOT))  # new code: restart
        await until(lambda: len(engine.created) == 2)
        first, second = engine.created
        assert first.stopped.is_set() and not second.stopped.is_set()
        assert engine.running["r1"].session is second
        commands.queue.put_nowait(StopBot("r1"))
        commands.queue.put_nowait(StopBot("unknown"))  # harmless
        await until(lambda: not engine.running)
        assert second.stopped.is_set()

    asyncio.run(with_engine(engine, scenario))
    assert len(engine.created) == 2
    assert [h.strategy_class for h in engine.hosts] == ["Bot", "OtherBot"]
    assert engine.workers_exited()
    assert engine.statuses.of("r1") == ["running", "stopped", "running", "stopped"]


def test_a_failing_session_stops_only_its_own_bot(caplog):
    commands = Commands([start("bad"), start("good")])
    engine = RecordingEngine(
        commands, fail={"bad": StreamRejected(4401, "invalid_token")}
    )

    async def scenario():
        await until(lambda: len(engine.created) == 2 and "bad" not in engine.running)
        assert set(engine.running) == {"good"}

    with caplog.at_level(logging.ERROR, "bot_runner.engine"):
        asyncio.run(with_engine(engine, scenario))
    assert "bot run bad stopped" in caplog.text
    assert engine.workers_exited()  # the failed bot's worker too
    assert engine.statuses.of("bad") == ["failed"]
    assert "4401" in engine.statuses.reason("bad")
    assert engine.statuses.of("good") == ["running", "stopped"]


def test_missing_credentials_keep_a_bot_from_starting(caplog):
    def credentials(command):
        if command.account_id == "nobody":
            raise CredentialError("no token for account nobody")
        return StaticToken("t")

    commands = Commands([start("r1", account="nobody"), start("r2")])
    engine = RecordingEngine(commands, credentials=credentials)

    async def scenario():
        await until(lambda: "r2" in engine.running)
        assert "r1" not in engine.running

    with caplog.at_level(logging.ERROR, "bot_runner.engine"):
        asyncio.run(with_engine(engine, scenario))
    assert "no token for account nobody" in caplog.text
    assert len(engine.hosts) == 1  # no worker was spawned for r1
    assert engine.statuses.of("r1") == ["failed"]
    assert engine.statuses.reason("r1") == "no token for account nobody"


def test_reports_survive_a_status_outage_without_holding_up_bots():
    commands = Commands([start("r1")])
    engine = RecordingEngine(commands, statuses=Statuses(fail_first=1))

    async def scenario():
        await until(lambda: engine.created and engine.created[0].started.is_set())
        # The bot runs although its "running" report could not be sent yet.
        assert "r1" in engine.running
        await until(lambda: engine.statuses.of("r1") == ["running"], timeout=5)

    asyncio.run(with_engine(engine, scenario))
    assert engine.statuses.of("r1") == ["running", "stopped"]  # flushed on exit


def test_shutdown_waits_for_a_bot_that_was_already_stopping():
    commands = Commands()
    engine = RecordingEngine(commands)
    finished = []

    class SlowStop(FakeSession):
        async def run_async(self):
            await self.stopped.wait()
            await asyncio.sleep(0.2)  # e.g. cancel-on-exit in progress
            finished.append(self.command.bot_run_id)

    engine.create_session = lambda command, host, credentials: (
        engine.created.append(SlowStop(command)) or engine.created[-1]
    )

    async def scenario():
        commands.queue.put_nowait(start("r1"))
        await until(lambda: "r1" in engine.running)
        commands.queue.put_nowait(StopBot("r1"))
        await until(lambda: "r1" not in engine.running)
        # The engine stops while r1 is still finishing its stop.

    asyncio.run(with_engine(engine, scenario))
    assert finished == ["r1"]


# ---- Redis source ------------------------------------------------------------


def test_redis_source_reads_the_backlog_then_follows(caplog):
    key = "bot-runner:test:commands"

    async def scenario():
        redis = fakeredis.FakeAsyncRedis()
        await redis.xadd(
            key, {"command": json.dumps({"type": "stop", "bot_run_id": "a"})}
        )
        await redis.xadd(key, {"command": "garbage"})
        source = RedisCommands(redis, key, block_ms=50)
        assert await source.backlog() == [StopBot("a")]

        follow = source.follow()
        await redis.xadd(
            key, {"command": json.dumps({"type": "stop", "bot_run_id": "b"})}
        )
        assert await asyncio.wait_for(anext(follow), 5) == StopBot("b")
        await follow.aclose()

        # A new reader starts from the beginning of the stream again.
        assert await RedisCommands(redis, key).backlog() == [StopBot("a"), StopBot("b")]

    with caplog.at_level(logging.ERROR, "bot_runner.engine.commands"):
        asyncio.run(scenario())
    assert "skipping stream entry" in caplog.text


# ---- Deployment settings -------------------------------------------------------


def test_redis_password_comes_from_a_file(tmp_path):
    secret = tmp_path / "redis-password"
    secret.write_text("s3cret\n")
    config = EngineConfig(
        "http://x", "redis://engine@redis", redis_password_file=secret
    )
    assert config.redis_password() == "s3cret"
    assert EngineConfig("http://x", "redis://x").redis_password() is None
    assert "s3cret" not in repr(config)
    secret.write_text("\n")
    with pytest.raises(ValueError, match="empty"):
        config.redis_password()
    with pytest.raises(ValueError, match="cannot read"):
        EngineConfig(
            "http://x", "redis://x", redis_password_file=tmp_path / "missing"
        ).redis_password()


def test_action_latency_is_read_in_milliseconds(monkeypatch):
    monkeypatch.setenv("EXCHANGE_URL", "http://x")
    monkeypatch.setenv("REDIS_URL", "redis://x")
    monkeypatch.setenv("BOT_TOKENS_DIR", "tokens")
    assert EngineConfig.from_env().session("b", None).action_latency is None
    monkeypatch.setenv("ACTION_LATENCY", "20-150")
    config = EngineConfig.from_env()
    assert config.session("b", None).action_latency == (0.02, 0.15)
    assert parse_latency("50") == (0.05, 0.05)
    for bad in ("fast", "150-20", "-5"):
        with pytest.raises(ValueError, match="ACTION_LATENCY"):
            parse_latency(bad)


def test_request_pacing_is_set_per_engine(monkeypatch):
    monkeypatch.setenv("EXCHANGE_URL", "http://x")
    monkeypatch.setenv("REDIS_URL", "redis://x")
    monkeypatch.setenv("BOT_TOKENS_DIR", "tokens")
    assert EngineConfig.from_env().session("b", None).max_requests_per_second == 20
    monkeypatch.setenv("MAX_REQUESTS_PER_SECOND", "100")
    assert EngineConfig.from_env().session("b", None).max_requests_per_second == 100
    monkeypatch.setenv("MAX_REQUESTS_PER_SECOND", "0")
    assert EngineConfig.from_env().session("b", None).max_requests_per_second is None


def test_the_engine_touches_its_heartbeat_file_while_running(tmp_path):
    alive = tmp_path / "alive"
    config = EngineConfig("http://x", "redis://x", heartbeat_file=alive)
    engine = Engine(config, Commands(), credentials=lambda command: StaticToken("t"))

    async def scenario():
        await until(alive.exists)

    asyncio.run(with_engine(engine, scenario))


def test_redis_commands_backlog_is_retry_safe_and_skips_invalid_batches():
    from bot_runner.engine.command_source import RedisCommands

    valid = {
        "command": json.dumps(
            {
                "type": "stop",
                "bot_run_id": "r1",
            }
        )
    }
    invalid = {"command": "not-json"}

    class FlakyRedis:
        def __init__(self):
            self.calls = 0

        async def xread(self, streams, count=None, block=None):
            cursor = next(iter(streams.values()))
            self.calls += 1
            if cursor == "0":
                return [("k", [("1-0", invalid), ("2-0", invalid)])]
            if cursor == "2-0":
                if self.calls == 2:
                    raise RuntimeError("transient redis error")
                return [("k", [("3-0", valid)])]
            return []

    async def scenario():
        source = RedisCommands(FlakyRedis(), "k")
        with pytest.raises(RuntimeError, match="transient"):
            await source.backlog()
        # Retry starts over from "0", skips the all-invalid batch, and reads "3-0".
        commands = await source.backlog()
        assert [c.bot_run_id for c in commands] == ["r1"]
        assert source._last_id == "3-0"

    asyncio.run(scenario())
