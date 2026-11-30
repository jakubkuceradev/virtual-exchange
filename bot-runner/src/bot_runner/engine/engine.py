"""The engine: runs one ``Session`` per bot, as the website backend commands.

On start it reads the whole command backlog, keeps the latest command per bot
run and starts the bots that should be running; then it applies new commands
as they arrive. A start for a running bot with identical content is ignored;
with different content (new strategy code, account or instrument) the bot is
restarted. A session that fails stops only its own bot, and stays stopped
until the backend sends a new start.

Commands are applied one at a time, so a restart finishes stopping the old
session (including its cancel-on-exit) before the new one starts.

Each bot's strategy runs in its own worker process (``SubprocessHost``); the
engine only forwards the source code, and never imports or runs it.

Each bot run's state (running, failed, stopped) is reported to the backend
through a ``StatusSink``; see ``bot_runner.engine.status``.
"""

import asyncio
import functools
import logging
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import httpx2

from bot_runner.engine.command_source import CommandSource
from bot_runner.engine.commands import Command, StartBot, StopBot
from bot_runner.engine.config import EngineConfig
from bot_runner.engine.market_source import RedisMarketData
from bot_runner.engine.status import BotState, BotStatus, StatusSink
from bot_runner.host.base import HostError, StrategyHost
from bot_runner.host.loader import StrategyError
from bot_runner.host.subprocess_host import SubprocessHost
from bot_runner.session.credentials import (
    CredentialError,
    CredentialProvider,
    TokenDirectory,
)
from bot_runner.session.external_market import ExternalMarket
from bot_runner.session.session import FatalError, Session, install_stop_signals
from bot_runner.transport.exchange_comm import ExchangeRejected
from bot_runner.transport.stream import StreamRejected

#: Longer than a session's own cancel-on-exit timeout (10 s).
STOP_TIMEOUT = 15.0
REPORT_FLUSH_TIMEOUT = 5.0
#: Seconds between heartbeat-file touches; health checks allow a few misses.
HEARTBEAT_INTERVAL = 5.0

type Credentials = Callable[[StartBot], CredentialProvider]


def _token_files(directory: Path) -> Credentials:
    """Development credentials: one token file per account (see TokenDirectory)."""
    tokens = TokenDirectory(directory)

    def credentials(command: StartBot) -> CredentialProvider:
        return tokens.for_account(command.account_id)

    return credentials


@dataclass(slots=True)
class Running:
    command: StartBot
    session: Session
    task: asyncio.Task


class Engine:
    def __init__(
        self,
        config: EngineConfig,
        commands: CommandSource,
        *,
        credentials: Credentials | None = None,
        status: StatusSink | None = None,
        transport: httpx2.AsyncBaseTransport | None = None,
        market_data: RedisMarketData | None = None,
    ) -> None:
        self.config = config
        self.logger = logging.getLogger("bot_runner.engine")
        #: Sessions by bot run ID.
        self.running: dict[str, Running] = {}
        self._commands = commands
        self._credentials = credentials or _token_files(config.tokens_dir)
        self._status = status
        # Reports wait here, so a Redis outage never blocks a bot.
        self._reports: asyncio.Queue[BotStatus] = asyncio.Queue()
        self._transport = transport
        self._stop = asyncio.Event()
        #: Another venue's market, shared by every session of this engine.
        self._market_data = market_data
        self.market = ExternalMarket(config.market_source) if market_data else None
        #: Sessions told to stop whose tasks have not ended yet.
        self._stopping: dict[asyncio.Task, str] = {}

    # ---- Running ---------------------------------------------------------

    def run(self) -> None:
        """Run until SIGINT/SIGTERM or ``stop()``, then stop every session."""

        async def main() -> None:
            install_stop_signals(self.stop)
            await self.run_async()

        asyncio.run(main())

    def stop(self) -> None:
        self._stop.set()

    async def run_async(self) -> None:
        publisher = asyncio.create_task(self._publish_reports())
        heartbeat = asyncio.create_task(self._heartbeat())
        background = [publisher, heartbeat]
        if self._market_data and self.market:
            follow = functools.partial(self._market_data.follow, self.market)
            background.append(
                asyncio.create_task(self._retrying("follow market data", follow))
            )
        try:
            executor = asyncio.create_task(self._serve())
            stopped = asyncio.create_task(self._stop.wait())
            # The follower retries forever; it ends only if its source ends.
            await asyncio.wait({executor, stopped}, return_when="FIRST_COMPLETED")
            for task in (executor, stopped):
                task.cancel()
            results = await asyncio.gather(executor, stopped, return_exceptions=True)
            if isinstance(results[0], Exception):
                self.logger.error("engine executor failed", exc_info=results[0])
                raise results[0]
        finally:
            await self._stop_all()
            # Best effort: deliver the final "stopped" reports.
            try:
                await asyncio.wait_for(self._reports.join(), REPORT_FLUSH_TIMEOUT)
            except TimeoutError:
                self.logger.warning(
                    "%d status reports not delivered", self._reports.qsize()
                )
            for task in background:
                task.cancel()
            await asyncio.gather(*background, return_exceptions=True)

    async def _heartbeat(self) -> None:
        """Touch the heartbeat file while the event loop is responsive."""
        path = self.config.heartbeat_file
        if path is None:
            return
        while True:
            try:
                path.touch()
            except OSError as error:
                self.logger.warning("cannot touch the heartbeat file: %s", error)
            await asyncio.sleep(HEARTBEAT_INTERVAL)

    # ---- Status ----------------------------------------------------------

    def _report(self, run_id: str, state: BotState, reason: str | None = None) -> None:
        self._reports.put_nowait(
            BotStatus(run_id, state, self.config.engine_id, reason, datetime.now(UTC))
        )

    async def _publish_reports(self) -> None:
        while True:
            status = await self._reports.get()
            try:
                if self._status is not None:
                    publish = functools.partial(self._status.publish, status)
                    await self._retrying("publish a status report", publish)
            finally:
                self._reports.task_done()

    async def _serve(self) -> None:
        backlog = await self._retrying(
            "read the command backlog", self._commands.backlog
        )
        latest: dict[str, Command] = {}
        for command in backlog:
            latest[command.bot_run_id] = command
        starts = [c for c in latest.values() if isinstance(c, StartBot)]
        self.logger.info(
            "backlog: %d commands, %d bots to run", len(backlog), len(starts)
        )
        for command in starts:
            await self.apply(command)
        await self._retrying("follow commands", self._follow)

    async def _follow(self) -> None:
        async for command in self._commands.follow():
            await self.apply(command)

    async def _retrying[T](self, what: str, operation: Callable[[], Awaitable[T]]) -> T:
        """Retry ``operation`` with capped backoff; sessions keep running."""
        failures = 0
        while True:
            try:
                return await operation()
            except Exception as error:
                failures += 1
                delay = min(30.0, 0.25 * 2**failures) * random.uniform(0.5, 1.0)
                self.logger.warning(
                    "could not %s (%r); retrying in %.1f s", what, error, delay
                )
                await asyncio.sleep(delay)

    # ---- Commands --------------------------------------------------------

    async def apply(self, command: Command) -> None:
        if isinstance(command, StopBot):
            if await self._stop_session(command.bot_run_id):
                self.logger.info("stopped bot run %s", command.bot_run_id)
            return
        current = self.running.get(command.bot_run_id)
        if current is not None:
            if current.command == command:
                return  # a repeated start
            self.logger.info(
                "restarting bot run %s with new settings", command.bot_run_id
            )
            await self._stop_session(command.bot_run_id)
        await self._start(command)

    async def _start(self, command: StartBot) -> None:
        """Start the bot's worker, then its session; strategy code never runs
        in the engine process."""
        run_id = command.bot_run_id
        try:
            credentials = self._credentials(command)
        except CredentialError as error:
            self.logger.error("cannot start bot run %s: %s", run_id, error)
            self._report(run_id, BotState.FAILED, str(error))
            return
        host = self.create_host(command)
        try:
            await host.start(command.strategy.source)
        except (StrategyError, HostError, OSError) as error:
            self.logger.error("cannot start bot run %s: %s", run_id, error)
            self._report(run_id, BotState.FAILED, str(error))
            return
        session = self.create_session(command, host, credentials)
        task = asyncio.create_task(
            self._run_session(run_id, session, host), name=run_id
        )
        self.running[run_id] = Running(command, session, task)
        self.logger.info(
            "started bot run %s: %s (%s) for account %s",
            run_id,
            host.strategy_class,
            command.strategy.strategy_id,
            command.account_id,
        )

    def create_host(self, command: StartBot) -> SubprocessHost:
        return SubprocessHost(
            command.bot_run_id,
            call_timeout=self.config.callback_timeout,
            load_timeout=self.config.load_timeout,
        )

    def create_session(
        self, command: StartBot, host: StrategyHost, credentials: CredentialProvider
    ) -> Session:
        config = self.config.session(
            command.bot_run_id, command.instrument_id, command.action_latency
        )
        return Session(
            host, config, credentials, transport=self._transport, market=self.market
        )

    async def _run_session(
        self, run_id: str, session: Session, host: SubprocessHost
    ) -> None:
        async def report_running() -> None:
            await session.started.wait()
            self._report(run_id, BotState.RUNNING)

        watcher = asyncio.create_task(report_running())
        state, reason = BotState.STOPPED, None
        try:
            await session.run_async()
        except (
            StreamRejected,
            FatalError,
            CredentialError,
            ExchangeRejected,
            HostError,
        ) as error:
            self.logger.error("bot run %s stopped: %s", run_id, error)
            state, reason = BotState.FAILED, str(error)
        except Exception as error:
            self.logger.exception("bot run %s failed", run_id)
            state, reason = BotState.FAILED, f"unexpected error: {error!r}"
        finally:
            watcher.cancel()
            await asyncio.shield(host.close())
            current = self.running.get(run_id)
            if current is not None and current.session is session:
                del self.running[run_id]
            self._report(run_id, state, reason)

    async def _stop_session(self, run_id: str) -> bool:
        current = self.running.pop(run_id, None)
        if current is None:
            return False
        current.session.stop()
        # Tracked until it ends, so _stop_all still waits for it if the command
        # that is stopping it gets cancelled by an engine shutdown.
        self._stopping[current.task] = run_id
        current.task.add_done_callback(lambda task: self._stopping.pop(task, None))
        await self._finish(current.task, run_id)
        return True

    async def _finish(self, task: asyncio.Task, run_id: str) -> None:
        try:
            await asyncio.wait_for(asyncio.shield(task), STOP_TIMEOUT)
        except TimeoutError:
            self.logger.warning("bot run %s did not stop in time; cancelling", run_id)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _stop_all(self) -> None:
        await asyncio.gather(
            *(self._stop_session(run_id) for run_id in list(self.running)),
            *(
                self._finish(task, run_id)
                for task, run_id in list(self._stopping.items())
            ),
        )
