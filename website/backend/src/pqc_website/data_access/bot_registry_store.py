"""Bots that participants registered: what they asked for and what runs.

Each bot has two states. `desired` is what the user last asked for; the
backend sends the bot runner a start or stop command to match it. `status` is
what is known about the bot's process: `starting` or `stopping` until the
runner reports, then the runner's `running`, `stopped` or `failed`.

An account may want at most one bot running, because a bot treats every order
on its account as its own.
"""

import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from pqc_website.data_access.database import Database, Statements, micros, moment


class Desired(StrEnum):
    """What the user last asked a bot to do."""

    RUNNING = "running"
    STOPPED = "stopped"


class BotStatus(StrEnum):
    """What is known about a bot's process."""

    STARTING = "starting"  # start sent, the runner has not reported yet
    STOPPING = "stopping"  # stop sent, the runner has not reported yet
    RUNNING = "running"
    STOPPED = "stopped"
    FAILED = "failed"


# Statuses in which the runner holds a session for the bot.
_ALIVE = (BotStatus.STARTING, BotStatus.RUNNING)


class UnknownBot(LookupError):
    """No bot has this id."""


class BotNameTaken(ValueError):
    """The account already has a bot with this name."""


class AccountBusy(ValueError):
    """Another bot of the same account is already wanted running."""


class BotRunning(ValueError):
    """The bot is wanted running, so it cannot be deleted."""


_SELECT_BOT = (
    "SELECT id, account_id, name, script_path, script_sha256, created_at, "
    "desired, status, status_reason, status_at, instrument_id, run_id FROM bots"
)


@dataclass(frozen=True, slots=True)
class Bot:
    bot_id: int
    account_id: str
    name: str
    script_path: str  # relative to the state directory
    script_sha256: str
    created_at: datetime
    desired: Desired
    status: BotStatus | None  # None until the bot is first started
    status_reason: str | None
    status_at: datetime | None
    #: The instrument it runs, or last ran, on; None until first started.
    instrument_id: str | None
    #: Unique identifier of the active or most recent run; None until first started.
    run_id: str | None = None

    @classmethod
    def load(cls, statements: Statements, bot_id: int) -> Bot:
        """Read one bot; raise UnknownBot if no bot has this id."""
        row = statements.fetch_one(f"{_SELECT_BOT} WHERE id = ?", (bot_id,))
        if row is None:
            raise UnknownBot(f"No bot with id {bot_id}")
        return cls.from_row(row)

    @classmethod
    def from_row(cls, row: tuple) -> Bot:
        """Build a bot from one row of `_SELECT_BOT`."""
        (
            bot_id,
            account_id,
            name,
            script_path,
            script_sha256,
            created_at,
            desired,
            status,
            status_reason,
            status_at,
            instrument_id,
            run_id,
        ) = row
        return cls(
            bot_id=bot_id,
            account_id=account_id,
            name=name,
            script_path=script_path,
            script_sha256=script_sha256,
            created_at=moment(created_at),
            desired=Desired(desired),
            status=None if status is None else BotStatus(status),
            status_reason=status_reason,
            status_at=None if status_at is None else moment(status_at),
            instrument_id=instrument_id,
            run_id=run_id,
        )


class BotRegistryStore:
    """Read and write the bot registry tables of the website database."""

    def __init__(self, database: Database) -> None:
        self._db = database

    # ---- Registering ----

    def add(
        self,
        account_id: str,
        name: str,
        script_path: str,
        script_sha256: str,
        now: datetime,
    ) -> Bot:
        """Register a stopped bot."""
        try:
            bot_id = self._db.insert(
                "INSERT INTO bots "
                "(account_id, name, script_path, script_sha256, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (account_id, name, script_path, script_sha256, micros(now)),
            )
        except sqlite3.IntegrityError:
            raise BotNameTaken(
                f"Account {account_id} already has a bot named {name!r}"
            ) from None
        return self.get(bot_id)

    # ---- Reads ----

    def get(self, bot_id: int) -> Bot:
        return Bot.load(self._db, bot_id)

    def for_account(self, account_id: str) -> list[Bot]:
        rows = self._db.fetch_all(
            f"{_SELECT_BOT} WHERE account_id = ? ORDER BY id", (account_id,)
        )
        return [Bot.from_row(row) for row in rows]

    def count_for_account(self, account_id: str) -> int:
        (count,) = self._db.fetch_one(
            "SELECT count(*) FROM bots WHERE account_id = ?", (account_id,)
        )
        return count

    def uses_script(self, script_sha256: str) -> bool:
        """Whether any bot still runs the strategy file with this hash."""
        row = self._db.fetch_one(
            "SELECT 1 FROM bots WHERE script_sha256 = ? LIMIT 1", (script_sha256,)
        )
        return row is not None

    # ---- What the user asks for ----

    def request_start(self, bot_id: int, instrument_id: str, now: datetime) -> Bot:
        """Record that the user wants the bot running on an instrument.

        The caller then sends the start command. A bot already starting or
        running on that instrument is returned unchanged; starting it on
        another instrument or while it is still stopping is refused until it
        has stopped so the previous run cannot be orphaned.
        """
        with self._db.transaction() as tx:
            bot = Bot.load(tx, bot_id)
            if (
                bot.desired is Desired.RUNNING
                and bot.status in _ALIVE
                and bot.instrument_id == instrument_id
            ):
                return bot
            if bot.status is BotStatus.STOPPING or (
                bot.desired is Desired.RUNNING and bot.status in _ALIVE
            ):
                raise AccountBusy(f"Account {bot.account_id} already has a bot running")
            run_id = f"{bot_id}:{uuid.uuid4().hex}"
            try:
                tx.execute(
                    "UPDATE bots SET desired = ?, status = ?, status_reason = NULL, "
                    "status_at = ?, instrument_id = ?, run_id = ? WHERE id = ?",
                    (
                        Desired.RUNNING,
                        BotStatus.STARTING,
                        micros(now),
                        instrument_id,
                        run_id,
                        bot_id,
                    ),
                )
            except sqlite3.IntegrityError:
                raise AccountBusy(
                    f"Account {bot.account_id} already has a bot running"
                ) from None
        return self.get(bot_id)

    def request_stop(self, bot_id: int, now: datetime) -> Bot:
        """Record that the user wants the bot stopped.

        The caller then sends the stop command. The runner reports only on
        bots it holds a session for, so a bot that is not alive is marked
        stopped at once instead of waiting for a report.
        """
        with self._db.transaction() as tx:
            bot = Bot.load(tx, bot_id)
            if bot.desired is Desired.STOPPED:
                return bot
            status = BotStatus.STOPPING if bot.status in _ALIVE else BotStatus.STOPPED
            tx.execute(
                "UPDATE bots SET desired = ?, status = ?, status_reason = NULL, "
                "status_at = ? WHERE id = ?",
                (Desired.STOPPED, status, micros(now), bot_id),
            )
        return self.get(bot_id)

    def delete(self, bot_id: int) -> Bot:
        """Remove a stopped bot; return what was removed."""
        with self._db.transaction() as tx:
            bot = Bot.load(tx, bot_id)
            if bot.desired is Desired.RUNNING or bot.status is BotStatus.STOPPING:
                raise BotRunning(f"Bot {bot_id} is running; stop it first")
            tx.execute("DELETE FROM bots WHERE id = ?", (bot_id,))
        return bot

    # ---- What the runner reports ----

    def record_status(
        self, run_id: str, status: BotStatus, reason: str | None, at: datetime
    ) -> bool:
        """Store a report from the bot runner; return whether it was applied.

        Reports are matched by ``run_id``, so reports from earlier runs or
        deleted bots are ignored without comparing clocks across services.
        """
        allowed = (
            (BotStatus.STARTING,)
            if status is BotStatus.RUNNING
            else (BotStatus.STARTING, BotStatus.RUNNING, BotStatus.STOPPING)
        )
        placeholders = ", ".join("?" for _ in allowed)
        changed = self._db.execute(
            "UPDATE bots SET status = ?, status_reason = ?, status_at = ? "
            f"WHERE run_id = ? AND status IN ({placeholders})",
            (status, reason, micros(at), run_id, *allowed),
        )
        return changed > 0
