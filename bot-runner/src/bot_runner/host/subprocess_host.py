"""Run a strategy in its own worker process; the engine's only host.

The worker (``bot_runner.host.worker``) starts in a fresh temporary directory
with an empty environment and isolated mode (``-I``), so strategy code sees no
token, no Redis address and no other bot. Every request waits for its reply
under a deadline; a worker that times out, exits or breaks the protocol is
killed and the host raises ``HostError``, which stops only its own session.
The engine's event loop never runs strategy code, so a slow strategy cannot
stall the WebSocket reader or other bots.

``command_prefix`` lets a sandbox (nsjail, a container runner) wrap the worker
command later without changing this class.
"""

import asyncio
import json
import logging
import math
import shutil
import sys
import tempfile
from collections.abc import Sequence
from typing import Any

from bot_runner.host.base import HostError
from bot_runner.host.events import Event
from bot_runner.host.loader import StrategyError
from bot_runner.host.wire import WireError, decode_action, encode, encode_event
from bot_runner.strategy.actions import Action
from bot_runner.strategy.context import Context

#: Longest protocol line; a context with every open order fits comfortably.
MAX_LINE = 16 * 1024 * 1024
STOP_GRACE = 2.0


class SubprocessHost:
    def __init__(
        self,
        name: str,
        *,
        call_timeout: float = 1.0,
        load_timeout: float = 5.0,
        command_prefix: Sequence[str] = (),
    ) -> None:
        self.name = name
        self.call_timeout = call_timeout
        self.load_timeout = load_timeout
        self.strategy_class: str | None = None
        self._prefix = tuple(command_prefix)
        self._timer_interval: float | None = None
        self._process: asyncio.subprocess.Process | None = None
        self._directory: str | None = None
        self._logs: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self._failed: str | None = None
        self.logger = logging.getLogger(f"bot_runner.worker.{name}")

    @property
    def timer_interval(self) -> float | None:
        return self._timer_interval

    async def start(self, source: str, class_name: str | None = None) -> None:
        """Spawn the worker and load the strategy; raises ``StrategyError`` for
        unusable code and ``HostError`` for a worker that fails."""
        try:
            self._directory = tempfile.mkdtemp(prefix="bot-worker-")
            self._process = await asyncio.create_subprocess_exec(
                *self._prefix,
                sys.executable,
                "-I",
                "-m",
                "bot_runner.host.worker",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=self._directory,
                env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
                limit=MAX_LINE,
                # Terminal signals (Ctrl+C) must not reach workers: the engine
                # stops them. If the engine dies, stdin closes and they exit.
                start_new_session=True,
            )
            self._logs = asyncio.create_task(self._forward_logs(self._process))
            reply = await self._request(
                {"op": "load", "source": source, "class": class_name},
                self.load_timeout,
            )
            if reply.get("ok") is not True:
                raise StrategyError(str(reply.get("error", "the worker refused")))
            self.strategy_class = str(reply.get("class"))
            interval = reply.get("timer_interval")
            if interval is not None and (
                isinstance(interval, bool)
                or not isinstance(interval, int | float)
                or not math.isfinite(interval)
                or interval <= 0
            ):
                raise StrategyError(
                    "timer_interval must be a positive finite number or None"
                )
            self._timer_interval = None if interval is None else float(interval)
        except BaseException:
            await asyncio.shield(self.close())
            raise

    async def call(self, event: Event, ctx: Context) -> list[Action]:
        request = {"op": "call", "event": encode_event(event), "ctx": encode(ctx)}
        reply = await self._request(request, self.call_timeout)
        try:
            return [decode_action(raw) for raw in reply["actions"]]
        except (KeyError, TypeError, WireError) as error:
            raise await self._fail(f"unusable reply: {error}") from None

    async def close(self) -> None:
        """Stop the worker (politely, then by force) and remove its directory."""
        process = self._process
        if process is not None and process.returncode is None:
            try:
                process.stdin.write(b'{"op": "stop"}\n')
                await process.stdin.drain()
                process.stdin.close()
                await asyncio.wait_for(process.wait(), STOP_GRACE)
            except TimeoutError, ConnectionError, OSError:
                _kill(process)
                await process.wait()
        if self._logs is not None:
            await asyncio.gather(self._logs, return_exceptions=True)
            self._logs = None
        if self._directory is not None:
            shutil.rmtree(self._directory, ignore_errors=True)
            self._directory = None

    async def _request(self, message: dict[str, Any], timeout: float) -> dict[str, Any]:
        if self._failed is not None:
            raise HostError(self._failed)
        async with self._lock:
            process = self._process
            try:
                process.stdin.write(json.dumps(message).encode() + b"\n")
                await process.stdin.drain()
                line = await asyncio.wait_for(process.stdout.readline(), timeout)
            except TimeoutError:
                raise await self._fail(f"no reply within {timeout:g} s") from None
            except (ConnectionError, OSError, ValueError) as error:
                # ValueError: a line longer than MAX_LINE.
                raise await self._fail(f"pipe failed: {error!r}") from None
            if not line:
                code = await process.wait()
                raise await self._fail(f"the worker exited (code {code})")
            try:
                reply = json.loads(line)
            except ValueError:
                raise await self._fail("garbled reply") from None
            if not isinstance(reply, dict):
                raise await self._fail("garbled reply")
            if "error" in reply and "ok" not in reply:
                raise await self._fail(
                    f"the worker refused a request: {reply['error']}"
                )
            return reply

    async def _fail(self, reason: str) -> HostError:
        """Kill the worker for good; every later request fails the same way."""
        self._failed = f"strategy worker failed: {reason}"
        if self._process is not None and self._process.returncode is None:
            _kill(self._process)
            await self._process.wait()
        self.logger.error("%s", self._failed)
        return HostError(self._failed)

    async def _forward_logs(self, process: asyncio.subprocess.Process) -> None:
        """Log the worker's stderr (strategy logs, prints, tracebacks)."""
        while line := await process.stderr.readline():
            self.logger.info("%s", line.decode(errors="replace").rstrip())


def _kill(process: asyncio.subprocess.Process) -> None:
    try:
        process.kill()
    except ProcessLookupError:
        pass  # it already exited
