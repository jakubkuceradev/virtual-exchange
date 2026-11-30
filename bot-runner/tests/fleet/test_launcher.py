"""The launcher starts the fleet file's bots and stops the ones removed."""

import asyncio
import json
from pathlib import Path

import fakeredis
import pytest

from bot_runner.engine.commands import StartBot, parse_command
from bot_runner.host.loader import load_strategy_class
from bot_runner.launcher import FleetError, launch, load_fleet

FLEET = Path(__file__).parents[2] / "fleet" / "operators.toml"
KEY = "bot-runner:operators:commands"


def test_the_fleet_has_its_makers_takers_and_copiers_that_all_load(tmp_path):
    fleet = load_fleet(FLEET)
    assert fleet.engine_id == "operators"
    names = [bot.name for bot in fleet.bots]
    assert sum(n.startswith("mm-") for n in names) == 15
    assert sum(n.startswith("tk-") for n in names) == 15
    assert sum(n.startswith("qm-") for n in names) == 5  # priced off QCX itself
    assert sum(n.startswith("cp-") for n in names) == 5
    for bot in fleet.bots:
        command = parse_command({"command": json.dumps(bot.start_command())})
        assert isinstance(command, StartBot)
        assert command.bot_run_id == f"fleet:{bot.name}"
        assert command.instrument_id == "QCX-EUR"
        # As a worker loads it: exactly one strategy class, with these params.
        cls = load_strategy_class(command.strategy.source, tmp_path)
        cls()
        assert vars(__import__(cls.__module__))["PARAMS"] == bot.params
    fast = {b.name: b.start_command().get("action_latency_ms") for b in fleet.bots}
    # Only the tick-tight makers react faster than the engine's latency.
    assert {n for n, latency in fast.items() if latency} == {"mm-04", "mm-10", "mm-13"}


def commands(entries) -> list[dict]:
    return [json.loads(fields[b"command"]) for _, fields in entries]


def write_fleet(tmp_path: Path, names: list[str]) -> Path:
    strategy = tmp_path / "s.py"
    strategy.write_text((FLEET.parent / "strategies" / "taker.py").read_text())
    bots = "".join(
        f'\n[[bots]]\nname = "{n}"\naccount_id = "{n}"\nstrategy = "s.py"\n'
        f'params = {{ size = "0.01" }}\n'
        for n in names
    )
    path = tmp_path / "fleet.toml"
    path.write_text(f'engine_id = "operators"\n{bots}')
    return path


def test_relaunching_stops_only_fleet_bots_that_were_removed(tmp_path):
    async def main():
        redis = fakeredis.FakeAsyncRedis()
        # A bot started by hand on the same engine is not the launcher's.
        await redis.xadd(
            KEY, {"command": json.dumps({"type": "stop", "bot_run_id": "op-mm-1"})}
        )
        assert await launch(redis, load_fleet(write_fleet(tmp_path, ["a", "b"]))) == (
            2,
            0,
        )
        assert await launch(redis, load_fleet(write_fleet(tmp_path, ["a"]))) == (1, 1)
        assert await launch(redis, load_fleet(write_fleet(tmp_path, ["a"]))) == (1, 0)
        return commands(await redis.xrange(KEY))

    sent = asyncio.run(main())
    assert [(c["type"], c["bot_run_id"]) for c in sent] == [
        ("stop", "op-mm-1"),
        ("start", "fleet:a"),
        ("start", "fleet:b"),
        ("start", "fleet:a"),
        ("stop", "fleet:b"),
        ("start", "fleet:a"),
    ]
    # Relaunching sends an identical start, which the engine ignores.
    assert sent[1] == sent[3] == sent[5]


def test_two_bots_on_one_account_are_refused(tmp_path):
    path = write_fleet(tmp_path, ["a", "b"])
    path.write_text(path.read_text().replace('account_id = "b"', 'account_id = "a"'))
    with pytest.raises(FleetError, match="two bots"):
        load_fleet(path)
