"""Participants' bots: register a strategy, start and stop it, follow reports.

The registry decides what each bot should be doing (`desired`); the bot runner
does it and reports back (`status`). Every start or stop is recorded first and
then sent to the runner. If sending fails, the user simply asks again: the
same command is sent once more, and the runner ignores a start for a bot it
already runs and a stop for one it does not.

Strategy files are kept under `<state dir>/strategies/`, named by the SHA-256
of their text, and never overwritten.
"""

import ast
import asyncio
import hashlib
import logging
import os
from datetime import datetime
from pathlib import Path

from pqc_website.bot_runner_client import BotRunnerClient, BotRunnerUnavailable, Report
from pqc_website.data_access.bot_registry_store import (
    Bot,
    BotRegistryStore,
    BotStatus,
    UnknownBot,
)

_log = logging.getLogger(__name__)

STRATEGIES_DIR = "strategies"
MAX_BOTS_PER_ACCOUNT = 10
MAX_NAME_LENGTH = 64
MAX_SOURCE_BYTES = 256 * 1024
REPORT_RETRY_DELAY = 5.0  # seconds between attempts to reach Redis

# What the bot runner may report; `starting` and `stopping` are ours.
_REPORTED = {BotStatus.RUNNING, BotStatus.STOPPED, BotStatus.FAILED}


class InvalidBot(ValueError):
    """The bot's name or strategy source is not acceptable."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


class TooManyBots(ValueError):
    """The account already has the most bots it may keep."""


class BotRegistry:
    """What participants can do with their bots."""

    def __init__(
        self, store: BotRegistryStore, state_dir: Path, runner: BotRunnerClient
    ) -> None:
        self._store = store
        self._state_dir = Path(state_dir)
        self._runner = runner

    # ---- Reads ----

    def bots(self, account_id: str) -> list[Bot]:
        return self._store.for_account(account_id)

    # ---- Registering ----

    def register(self, account_id: str, name: str, source: str, now: datetime) -> Bot:
        """Check and save a strategy, then register it as a stopped bot.

        The source is only parsed, never run: the bot runner finds the
        strategy class when it starts the bot.
        """
        if self._store.count_for_account(account_id) >= MAX_BOTS_PER_ACCOUNT:
            raise TooManyBots(
                f"An account may keep at most {MAX_BOTS_PER_ACCOUNT} bots"
            )
        name = _checked_name(name)
        _check_source(source)
        script_path, sha256 = self._save_script(source)
        try:
            return self._store.add(account_id, name, script_path, sha256, now)
        except Exception:
            if not self._store.uses_script(sha256):
                (self._state_dir / script_path).unlink(missing_ok=True)
            raise

    def _save_script(self, source: str) -> tuple[str, str]:
        """Write the source once under its hash; return (relative path, hash)."""
        sha256 = hashlib.sha256(source.encode()).hexdigest()
        relative = f"{STRATEGIES_DIR}/{sha256}.py"
        path = self._state_dir / relative
        if not path.exists():
            path.parent.mkdir(exist_ok=True)
            partial = path.with_name(f".{sha256}.partial")
            partial.write_text(source, encoding="utf-8")
            os.replace(partial, path)
        return relative, sha256

    # ---- Starting and stopping ----

    async def start(
        self, account_id: str, bot_id: int, instrument_id: str, now: datetime
    ) -> Bot:
        """Record that the user wants the bot running on an instrument, then
        tell the runner. The caller checks that the exchange lists it."""
        self._owned(account_id, bot_id)
        bot = self._store.request_start(bot_id, instrument_id, now)
        assert bot.run_id is not None
        source = (self._state_dir / bot.script_path).read_text(encoding="utf-8")
        await self._runner.start(
            bot_run_id=bot.run_id,
            account_id=bot.account_id,
            strategy_id=bot.script_sha256,
            name=bot.name,
            source=source,
            instrument_id=instrument_id,
        )
        return bot

    async def stop(self, account_id: str, bot_id: int, now: datetime) -> Bot:
        """Record that the user wants the bot stopped, then tell the runner."""
        self._owned(account_id, bot_id)
        bot = self._store.request_stop(bot_id, now)
        if bot.run_id is not None:
            await self._runner.stop(bot_run_id=bot.run_id)
        return bot

    def delete(self, account_id: str, bot_id: int) -> None:
        """Remove a stopped bot, and its strategy file once no bot uses it."""
        self._owned(account_id, bot_id)
        bot = self._store.delete(bot_id)
        if not self._store.uses_script(bot.script_sha256):
            (self._state_dir / bot.script_path).unlink(missing_ok=True)

    def _owned(self, account_id: str, bot_id: int) -> Bot:
        """The caller's bot; another account's bot looks like a missing one."""
        bot = self._store.get(bot_id)
        if bot.account_id != account_id:
            raise UnknownBot(f"No bot with id {bot_id}")
        return bot

    # ---- Reports from the bot runner ----

    def apply(self, report: Report) -> bool:
        """Record one runner report; return whether it changed a bot."""
        try:
            status = BotStatus(report.state)
        except ValueError:
            _log.warning("ignoring a report for %r: %r", report.bot_run_id, report)
            return False
        if status not in _REPORTED:
            _log.warning("ignoring an unexpected bot state: %r", report)
            return False
        return self._store.record_status(
            report.bot_run_id, status, report.reason, report.at
        )

    async def follow_reports(self) -> None:
        """Apply the runner's reports forever, retrying while Redis is down."""
        while True:
            try:
                async for report in self._runner.reports():
                    self.apply(report)
            except BotRunnerUnavailable as error:
                _log.warning("%s; retrying in %s s", error, REPORT_RETRY_DELAY)
                await asyncio.sleep(REPORT_RETRY_DELAY)


def _checked_name(name: str) -> str:
    name = name.strip()
    if not 0 < len(name) <= MAX_NAME_LENGTH or not name.isprintable():
        raise InvalidBot(
            "invalid_bot_name",
            f"A bot name has 1 to {MAX_NAME_LENGTH} printable characters",
        )
    return name


def _check_source(source: str) -> None:
    if not source.strip():
        raise InvalidBot("invalid_strategy", "The strategy file is empty")
    if len(source.encode()) > MAX_SOURCE_BYTES:
        raise InvalidBot(
            "strategy_too_large",
            f"A strategy file may have at most {MAX_SOURCE_BYTES} bytes",
        )
    try:
        ast.parse(source)
    except SyntaxError as error:
        raise InvalidBot(
            "invalid_strategy", f"Line {error.lineno}: {error.msg}"
        ) from None
    except ValueError, RecursionError, MemoryError:
        raise InvalidBot(
            "invalid_strategy", "The strategy is not valid Python"
        ) from None
