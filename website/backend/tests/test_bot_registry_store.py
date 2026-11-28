"""Exercise the bot registry store and the schema upgrade that adds it."""

import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from pqc_website.admin import main as admin
from pqc_website.data_access.bot_registry_store import (
    AccountBusy,
    BotNameTaken,
    BotRegistryStore,
    BotStatus,
    Desired,
    UnknownBot,
)
from pqc_website.data_access.database import Database, DatabaseError
from pqc_website.data_access.schema import COMPETITION_TABLES, SCHEMA_VERSION

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
LATER = NOW + timedelta(seconds=5)


@pytest.fixture
def bots() -> BotRegistryStore:
    return BotRegistryStore(Database.memory())


def register(bots: BotRegistryStore, account: str = "alice", name: str = "maker"):
    return bots.add(account, name, f"strategies/{account}-{name}.py", "ab" * 32, NOW)


def test_a_new_bot_is_stopped_and_has_no_status(bots):
    bot = register(bots)
    assert bot.account_id == "alice"
    assert bot.created_at == NOW
    assert bot.desired is Desired.STOPPED
    assert bot.status is None
    assert bots.for_account("alice") == [bot]
    assert bots.for_account("bob") == []


def test_names_are_unique_per_account(bots):
    register(bots, "alice", "maker")
    register(bots, "bob", "maker")
    with pytest.raises(BotNameTaken):
        register(bots, "alice", "maker")


def test_unknown_bots_are_refused(bots):
    with pytest.raises(UnknownBot):
        bots.get(42)
    with pytest.raises(UnknownBot):
        bots.request_start(42, "QC-EUR", NOW)
    assert bots.record_status(42, BotStatus.RUNNING, None, NOW) is False


def test_start_waits_for_the_runner_then_follows_its_reports(bots):
    bot = register(bots)
    started = bots.request_start(bot.bot_id, "QC-EUR", NOW)
    assert (started.desired, started.status) == (Desired.RUNNING, BotStatus.STARTING)
    assert bots.wanted_running() == [started]

    bots.record_status(bot.bot_id, BotStatus.RUNNING, None, LATER)
    running = bots.get(bot.bot_id)
    assert (running.status, running.status_at) == (BotStatus.RUNNING, LATER)
    # Asking again while it runs changes nothing.
    assert bots.request_start(bot.bot_id, "QC-EUR", LATER) == running

    bots.record_status(bot.bot_id, BotStatus.FAILED, "callback timed out", LATER)
    failed = bots.get(bot.bot_id)
    assert (failed.desired, failed.status) == (Desired.RUNNING, BotStatus.FAILED)
    assert failed.status_reason == "callback timed out"
    # A failed bot can be started again; the old reason is cleared.
    retried = bots.request_start(bot.bot_id, "QC-EUR", LATER)
    assert (retried.status, retried.status_reason) == (BotStatus.STARTING, None)


def test_stop_waits_for_the_runner_only_while_the_bot_is_alive(bots):
    alive = register(bots, name="alive")
    bots.request_start(alive.bot_id, "QC-EUR", NOW)
    stopping = bots.request_stop(alive.bot_id, LATER)
    assert (stopping.desired, stopping.status) == (Desired.STOPPED, BotStatus.STOPPING)

    dead = register(bots, name="dead")
    bots.request_start(dead.bot_id, "QC-EUR", NOW)
    bots.record_status(dead.bot_id, BotStatus.FAILED, "bad strategy", NOW)
    stopped = bots.request_stop(dead.bot_id, LATER)
    assert (stopped.desired, stopped.status) == (Desired.STOPPED, BotStatus.STOPPED)
    assert bots.wanted_running() == []


def test_an_account_wants_at_most_one_bot_running(bots):
    first = register(bots, name="first")
    second = register(bots, name="second")
    other = register(bots, "bob", "first")
    bots.request_start(first.bot_id, "QC-EUR", NOW)
    bots.request_start(other.bot_id, "QC-EUR", NOW)

    with pytest.raises(AccountBusy):
        bots.request_start(second.bot_id, "QC-EUR", NOW)
    assert bots.get(second.bot_id).desired is Desired.STOPPED  # rolled back

    bots.request_stop(first.bot_id, LATER)
    assert bots.request_start(second.bot_id, "QC-EUR", LATER).desired is Desired.RUNNING


def test_a_version_1_store_is_upgraded_by_migrate_store(tmp_path, capsys):
    path = Database.path(tmp_path)
    old = sqlite3.connect(path, autocommit=True)
    old.executescript(f"{COMPETITION_TABLES}\nPRAGMA user_version = 1;")
    old.execute("INSERT INTO marks VALUES (1, '100')")
    old.close()

    with pytest.raises(DatabaseError, match="migrate-store"):
        Database.open(tmp_path)

    assert admin(["--state-dir", str(tmp_path), "migrate-store"]) == 0
    assert "from schema version 1 to 4" in capsys.readouterr().out
    assert admin(["--state-dir", str(tmp_path), "migrate-store"]) == 0
    assert f"Already at schema version {SCHEMA_VERSION}" in capsys.readouterr().out

    database = Database.open(tmp_path)
    # Version 4 keeps marks per instrument; the single earlier series is dropped.
    assert database.fetch_one("SELECT count(*) FROM marks") == (0,)
    assert database.fetch_one("SELECT count(*) FROM baselines") == (0,)
    assert register(BotRegistryStore(database)).bot_id == 1
    # The backend holds the lock, so an upgrade cannot run underneath it.
    with pytest.raises(DatabaseError, match="Another website backend"):
        Database.migrate(tmp_path)
    database.close()


def test_a_start_on_another_instrument_starts_the_bot_again(bots):
    bot = register(bots)
    bots.request_start(bot.bot_id, "QC-EUR", NOW)
    bots.record_status(bot.bot_id, BotStatus.RUNNING, None, NOW)
    same = bots.request_start(bot.bot_id, "QC-EUR", LATER)
    assert (same.status, same.instrument_id) == (BotStatus.RUNNING, "QC-EUR")
    moved = bots.request_start(bot.bot_id, "QCX-EUR", LATER)
    assert (moved.status, moved.instrument_id) == (BotStatus.STARTING, "QCX-EUR")
