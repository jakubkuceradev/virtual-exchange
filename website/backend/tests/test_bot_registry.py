"""Exercise the bot registry service and its Redis link with an in-memory Redis."""

import json
from datetime import UTC, datetime, timedelta

import fakeredis
import pytest

from pqc_website.bot_runner_client import BotRunnerClient, BotRunnerUnavailable
from pqc_website.data_access.bot_registry_store import (
    BotRegistryStore,
    BotRunning,
    BotStatus,
    Desired,
    UnknownBot,
)
from pqc_website.data_access.database import Database
from pqc_website.service.bot_registry import BotRegistry, InvalidBot, TooManyBots

pytestmark = pytest.mark.anyio

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
LATER = NOW + timedelta(seconds=5)
SOURCE = "class Maker(BaseStrategy):\n    pass\n"
COMMANDS = "bot-runner:default:commands"
STATUS = "bot-runner:status"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def server():
    return fakeredis.FakeServer()


@pytest.fixture
def redis(server):
    return fakeredis.FakeAsyncRedis(server=server, decode_responses=True)


@pytest.fixture
def runner(redis):
    return BotRunnerClient(redis, block_ms=10)


@pytest.fixture
def registry(tmp_path, runner):
    return BotRegistry(BotRegistryStore(Database.memory()), tmp_path, runner)


async def sent_commands(redis) -> list[dict]:
    return [json.loads(f["command"]) for _, f in await redis.xrange(COMMANDS)]


async def report(redis, bot_id, state, at, reason=None) -> None:
    status = {
        "bot_run_id": str(bot_id),
        "state": state,
        "reason": reason,
        "engine_id": "default",
        "at": at.isoformat(),
    }
    await redis.xadd(STATUS, {"status": json.dumps(status)})


# ---- Registering ----


async def test_register_saves_the_script_once_under_its_hash(registry, tmp_path):
    first = registry.register("alice", " maker ", SOURCE, NOW)
    second = registry.register("bob", "maker", SOURCE, NOW)
    assert first.name == "maker"
    assert first.script_path == second.script_path
    assert first.script_path == f"strategies/{first.script_sha256}.py"
    assert (tmp_path / first.script_path).read_text() == SOURCE
    assert first.desired is Desired.STOPPED


@pytest.mark.parametrize(
    ("name", "source", "code"),
    [
        ("", SOURCE, "invalid_bot_name"),
        ("x" * 65, SOURCE, "invalid_bot_name"),
        ("tab\there", SOURCE, "invalid_bot_name"),
        ("maker", "", "invalid_strategy"),
        ("maker", "   \n\t ", "invalid_strategy"),
        ("maker", "def broken(:\n", "invalid_strategy"),
        ("maker", "x = 1\n" * 50_000, "strategy_too_large"),
    ],
)
async def test_bad_names_and_sources_are_refused(registry, name, source, code):
    with pytest.raises(InvalidBot) as refused:
        registry.register("alice", name, source, NOW)
    assert refused.value.code == code
    assert registry.bots("alice") == []


async def test_syntax_errors_say_where(registry):
    with pytest.raises(InvalidBot, match="Line 2"):
        registry.register("alice", "maker", "x = 1\ndef broken(:\n", NOW)


# ---- Starting and stopping ----


async def test_start_and_stop_send_the_bot_runner_commands(registry, redis):
    bot = registry.register("alice", "maker", SOURCE, NOW)

    started = await registry.start("alice", bot.bot_id, "QC-EUR", NOW)
    assert (started.desired, started.status) == (Desired.RUNNING, BotStatus.STARTING)
    assert started.run_id is not None
    stopped = await registry.stop("alice", bot.bot_id, LATER)
    assert (stopped.desired, stopped.status) == (Desired.STOPPED, BotStatus.STOPPING)

    assert await sent_commands(redis) == [
        {
            "type": "start",
            "bot_run_id": started.run_id,
            "account_id": "alice",
            "instrument_id": "QC-EUR",
            "strategy": {"id": bot.script_sha256, "name": "maker", "source": SOURCE},
        },
        {"type": "stop", "bot_run_id": started.run_id},
    ]


async def test_another_accounts_bot_looks_missing(registry, redis):
    bot = registry.register("alice", "maker", SOURCE, NOW)
    with pytest.raises(UnknownBot):
        await registry.start("bob", bot.bot_id, "QC-EUR", NOW)
    with pytest.raises(UnknownBot):
        await registry.stop("bob", bot.bot_id, NOW)
    assert await sent_commands(redis) == []
    assert registry.bots("alice")[0].desired is Desired.STOPPED


async def test_a_command_redis_refused_is_sent_again_on_retry(registry, server, redis):
    bot = registry.register("alice", "maker", SOURCE, NOW)
    server.connected = False
    with pytest.raises(BotRunnerUnavailable):
        await registry.start("alice", bot.bot_id, "QC-EUR", NOW)
    # The wish is recorded; asking again delivers the command.
    assert registry.bots("alice")[0].desired is Desired.RUNNING
    server.connected = True
    await registry.start("alice", bot.bot_id, "QC-EUR", LATER)
    assert [c["type"] for c in await sent_commands(redis)] == ["start"]


# ---- Reports ----


async def test_reports_update_the_status_in_stream_order(registry, runner, redis):
    bot = registry.register("alice", "maker", SOURCE, NOW)
    started = await registry.start("alice", bot.bot_id, "QC-EUR", NOW)
    await report(redis, started.run_id, "running", LATER)
    await report(redis, started.run_id, "failed", LATER, "callback timed out")

    reports = runner.reports()
    assert registry.apply(await anext(reports))
    assert registry.bots("alice")[0].status is BotStatus.RUNNING
    assert registry.apply(await anext(reports))
    failed = registry.bots("alice")[0]
    assert (failed.status, failed.status_reason) == (
        BotStatus.FAILED,
        "callback timed out",
    )


async def test_a_report_from_an_earlier_run_is_ignored_and_clock_skew_is_accepted(
    registry, runner, redis
):
    bot = registry.register("alice", "maker", SOURCE, NOW)
    first = await registry.start("alice", bot.bot_id, "QC-EUR", NOW)
    await registry.stop("alice", bot.bot_id, LATER)
    await report(redis, first.run_id, "stopped", LATER)
    assert registry.apply(await anext(runner.reports()))

    second = await registry.start("alice", bot.bot_id, "QC-EUR", LATER)
    # The `stopped` of an earlier run is ignored even if it arrives later.
    await report(redis, first.run_id, "stopped", LATER + timedelta(seconds=10))
    assert not registry.apply(await anext(runner.reports()))
    assert registry.bots("alice")[0].status is BotStatus.STARTING
    # A report for the current run with an earlier wall-clock timestamp still applies.
    await report(redis, second.run_id, "running", NOW)
    assert registry.apply(await anext(runner.reports()))
    assert registry.bots("alice")[0].status is BotStatus.RUNNING


async def test_malformed_and_foreign_reports_are_skipped(registry, runner, redis):
    bot = registry.register("alice", "maker", SOURCE, NOW)
    started = await registry.start("alice", bot.bot_id, "QC-EUR", NOW)
    await redis.xadd(STATUS, {"status": "not json"})
    await report(redis, "fleet:mm-01", "running", LATER)
    await report(redis, started.run_id, "starting", LATER)  # not the runner's state
    await report(redis, started.run_id, "running", LATER)

    reports = runner.reports()
    assert not registry.apply(await anext(reports))  # the malformed one is skipped
    assert not registry.apply(await anext(reports))
    assert registry.apply(await anext(reports))
    assert registry.bots("alice")[0].status is BotStatus.RUNNING


# ---- Limits and deleting ----


async def test_an_account_keeps_at_most_ten_bots(registry):
    for number in range(10):
        registry.register("alice", f"bot {number}", SOURCE, NOW)
    with pytest.raises(TooManyBots):
        registry.register("alice", "one more", SOURCE, NOW)
    assert len(registry.bots("alice")) == 10
    registry.register("bob", "first", SOURCE, NOW)  # the limit is per account
    registry.delete("alice", registry.bots("alice")[0].bot_id)
    registry.register("alice", "one more", SOURCE, NOW)


async def test_a_running_or_stopping_bot_must_be_stopped_before_deleting(
    registry, runner, redis
):
    bot = registry.register("alice", "maker", SOURCE, NOW)
    started = await registry.start("alice", bot.bot_id, "QC-EUR", NOW)
    with pytest.raises(BotRunning):
        registry.delete("alice", bot.bot_id)
    await registry.stop("alice", bot.bot_id, LATER)
    # Still stopping until the runner reports stopped.
    with pytest.raises(BotRunning):
        registry.delete("alice", bot.bot_id)
    await report(redis, started.run_id, "stopped", LATER)
    assert registry.apply(await anext(runner.reports()))
    registry.delete("alice", bot.bot_id)
    assert registry.bots("alice") == []


async def test_duplicate_name_does_not_leave_an_orphan_script(registry, tmp_path):
    from pqc_website.data_access.bot_registry_store import BotNameTaken

    registry.register("alice", "maker", SOURCE, NOW)
    unique_source = "class Other(BaseStrategy):\n    pass\n"
    with pytest.raises(BotNameTaken):
        registry.register("alice", "maker", unique_source, NOW)
    assert len(list((tmp_path / "strategies").glob("*.py"))) == 1


async def test_deleting_keeps_a_strategy_file_another_bot_uses(registry, tmp_path):
    shared = registry.register("alice", "one", SOURCE, NOW)
    other = registry.register("bob", "two", SOURCE, NOW)
    script = tmp_path / shared.script_path
    registry.delete("alice", shared.bot_id)
    assert script.exists()
    registry.delete("bob", other.bot_id)
    assert not script.exists()


async def test_another_accounts_bot_cannot_be_deleted(registry):
    bot = registry.register("alice", "maker", SOURCE, NOW)
    with pytest.raises(UnknownBot):
        registry.delete("bob", bot.bot_id)
    assert len(registry.bots("alice")) == 1
