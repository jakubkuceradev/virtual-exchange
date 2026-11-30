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
    assert bots.record_status("42:abc", BotStatus.RUNNING, None, NOW) is False


def test_start_waits_for_the_runner_then_follows_its_reports(bots):
    bot = register(bots)
    started = bots.request_start(bot.bot_id, "QC-EUR", NOW)
    assert (started.desired, started.status) == (Desired.RUNNING, BotStatus.STARTING)
    assert started.run_id is not None

    assert bots.record_status(started.run_id, BotStatus.RUNNING, None, LATER)
    running = bots.get(bot.bot_id)
    assert (running.status, running.status_at) == (BotStatus.RUNNING, LATER)
    # Asking again while it runs changes nothing.
    assert bots.request_start(bot.bot_id, "QC-EUR", LATER) == running

    assert bots.record_status(
        started.run_id, BotStatus.FAILED, "callback timed out", LATER
    )
    failed = bots.get(bot.bot_id)
    assert (failed.desired, failed.status) == (Desired.RUNNING, BotStatus.FAILED)
    assert failed.status_reason == "callback timed out"
    # A failed bot can be started again with a fresh run_id; old reason is cleared.
    retried = bots.request_start(bot.bot_id, "QC-EUR", LATER)
    assert (retried.status, retried.status_reason) == (BotStatus.STARTING, None)
    assert retried.run_id != started.run_id
    # Reports from the earlier run are ignored even if their timestamp is newer.
    assert not bots.record_status(started.run_id, BotStatus.STOPPED, None, LATER)


def test_stop_waits_for_the_runner_only_while_the_bot_is_alive(bots):
    alive = register(bots, name="alive")
    started_alive = bots.request_start(alive.bot_id, "QC-EUR", NOW)
    stopping = bots.request_stop(alive.bot_id, LATER)
    assert (stopping.desired, stopping.status) == (Desired.STOPPED, BotStatus.STOPPING)
    assert stopping.run_id == started_alive.run_id

    dead = register(bots, "bob", name="dead")
    started_dead = bots.request_start(dead.bot_id, "QC-EUR", NOW)
    bots.record_status(started_dead.run_id, BotStatus.FAILED, "bad strategy", NOW)
    stopped = bots.request_stop(dead.bot_id, LATER)
    assert (stopped.desired, stopped.status) == (Desired.STOPPED, BotStatus.STOPPED)


def test_an_account_wants_at_most_one_bot_running(bots):
    first = register(bots, name="first")
    second = register(bots, name="second")
    other = register(bots, "bob", "first")
    started = bots.request_start(first.bot_id, "QC-EUR", NOW)
    bots.request_start(other.bot_id, "QC-EUR", NOW)

    with pytest.raises(AccountBusy):
        bots.request_start(second.bot_id, "QC-EUR", NOW)
    assert bots.get(second.bot_id).desired is Desired.STOPPED  # rolled back

    # While still stopping, a second bot cannot start yet.
    bots.request_stop(first.bot_id, LATER)
    with pytest.raises(AccountBusy):
        bots.request_start(second.bot_id, "QC-EUR", LATER)

    # Once the runner confirms stopped, the second bot may start.
    assert bots.record_status(started.run_id, BotStatus.STOPPED, None, LATER)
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
    assert f"from schema version 1 to {SCHEMA_VERSION}" in capsys.readouterr().out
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


def test_moving_or_restarting_a_stopping_bot_waits_for_stop(bots):
    bot = register(bots)
    started = bots.request_start(bot.bot_id, "QC-EUR", NOW)
    bots.record_status(started.run_id, BotStatus.RUNNING, None, NOW)
    same = bots.request_start(bot.bot_id, "QC-EUR", LATER)
    assert (same.status, same.instrument_id) == (BotStatus.RUNNING, "QC-EUR")
    with pytest.raises(AccountBusy):
        bots.request_start(bot.bot_id, "QCX-EUR", LATER)

    bots.request_stop(bot.bot_id, LATER)
    with pytest.raises(AccountBusy):
        bots.request_start(bot.bot_id, "QC-EUR", LATER)

    assert bots.record_status(started.run_id, BotStatus.STOPPED, None, LATER)
    moved = bots.request_start(bot.bot_id, "QCX-EUR", LATER)
    assert (moved.status, moved.instrument_id) == (BotStatus.STARTING, "QCX-EUR")
    assert moved.run_id != started.run_id


def test_v4_to_v5_migration_backfills_run_id_for_active_bots(tmp_path):
    from pqc_website.data_access.schema import (
        BOT_INSTRUMENTS,
        BOT_REGISTRY_TABLES,
        MARKS_PER_INSTRUMENT,
    )

    path = Database.path(tmp_path)
    old = sqlite3.connect(path, autocommit=True)
    old.executescript(
        f"{COMPETITION_TABLES}{BOT_REGISTRY_TABLES}{BOT_INSTRUMENTS}"
        f"{MARKS_PER_INSTRUMENT}\nPRAGMA user_version = 4;"
    )
    old.execute(
        "INSERT INTO bots (id, account_id, name, script_path, script_sha256, "
        "created_at, desired, status, instrument_id) "
        "VALUES (7, 'alice', 'maker', 'strategies/a.py', 'aa', 1, 'running', 'running', 'QC-EUR')"
    )
    old.close()

    assert admin(["--state-dir", str(tmp_path), "migrate-store"]) == 0
    database = Database.open(tmp_path)
    store = BotRegistryStore(database)
    bot = store.get(7)
    assert bot.run_id == "7"
    # Idempotent start and stop/status reports continue to work on the migrated bot.
    assert store.request_start(7, "QC-EUR", LATER).run_id == "7"
    stopping = store.request_stop(7, LATER)
    assert stopping.run_id == "7"
    assert store.record_status("7", BotStatus.STOPPED, None, LATER)
    assert store.get(7).status is BotStatus.STOPPED
    database.close()


def test_deleted_bot_id_is_never_reused(bots):
    first = register(bots, "alice", "maker")
    bots.delete(first.bot_id)
    second = register(bots, "bob", "maker")
    assert second.bot_id > first.bot_id
