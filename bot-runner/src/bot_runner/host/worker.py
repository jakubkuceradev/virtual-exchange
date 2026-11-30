"""The worker: runs one strategy in its own process for a ``SubprocessHost``.

Started as ``python -I -m bot_runner.host.worker`` in a fresh directory with an
empty environment. It speaks one JSON object per line on its original stdin and
stdout; before loading any strategy code it moves that channel to private file
descriptors and points fds 0/1 at /dev/null and stderr, so a strategy's
``input()`` or ``print()`` cannot touch the protocol. Everything written to
stderr (logs, prints, tracebacks) is logged by the engine under the bot's name.

Requests and replies:

- ``{"op": "load", "source": "...", "class": null}`` →
  ``{"ok": true, "class": "Name", "timer_interval": 5.0}`` or
  ``{"ok": false, "error": "..."}``
- ``{"op": "call", "event": {...}, "ctx": {...}}`` → ``{"actions": [...]}``;
  a callback that raises gives no actions, as in ``InProcessHost``
- ``{"op": "stop"}`` or end of input → the worker exits

A request it cannot understand gets ``{"error": "..."}`` and the host treats the
worker as failed.
"""

import json
import logging
import math
import os
import sys
from pathlib import Path
from typing import Any, TextIO

from bot_runner.host.inprocess import InProcessHost
from bot_runner.host.loader import StrategyError, load_strategy_class
from bot_runner.host.wire import (
    WireError,
    decode_context,
    decode_event,
    encode_action,
)


def take_over_stdio() -> tuple[TextIO, TextIO]:
    """Return the protocol channel; leave strategy code only stderr."""
    requests = os.fdopen(os.dup(0), "r", encoding="utf-8")
    replies = os.fdopen(os.dup(1), "w", encoding="utf-8", buffering=1)
    devnull = os.open(os.devnull, os.O_RDONLY)
    os.dup2(devnull, 0)
    os.close(devnull)
    os.dup2(2, 1)  # even C-level writes to stdout land on stderr
    sys.stdin = open(os.devnull, encoding="utf-8")  # noqa: SIM115
    sys.stdout = sys.stderr
    return requests, replies


def serve(requests: TextIO, replies: TextIO) -> None:
    host: InProcessHost | None = None
    for line in requests:
        try:
            request = json.loads(line)
            op = request["op"]
        except (ValueError, KeyError, TypeError) as error:
            _reply(replies, {"error": f"bad request: {error!r}"})
            continue
        if op == "stop":
            return
        if op == "load" and host is None:
            try:
                cls = load_strategy_class(
                    request["source"], Path.cwd(), request.get("class")
                )
                strategy = cls()
            except StrategyError as error:
                _reply(replies, {"ok": False, "error": str(error)})
                continue
            except Exception as error:
                logging.getLogger("bot_runner.worker").exception(
                    "strategy setup failed"
                )
                _reply(
                    replies, {"ok": False, "error": f"strategy setup failed: {error!r}"}
                )
                continue
            host = InProcessHost(strategy)
            interval = host.timer_interval
            if interval is not None and (
                isinstance(interval, bool)
                or not isinstance(interval, int | float)
                or not math.isfinite(interval)
                or interval <= 0
            ):
                _reply(
                    replies,
                    {
                        "ok": False,
                        "error": "timer_interval must be a positive finite number or None",
                    },
                )
                host = None
                continue
            _reply(
                replies,
                {
                    "ok": True,
                    "class": cls.__name__,
                    "timer_interval": float(interval) if interval is not None else None,
                },
            )
        elif op == "call" and host is not None:
            try:
                event = decode_event(request["event"])
                ctx = decode_context(request["ctx"])
            except (WireError, KeyError, TypeError) as error:
                _reply(replies, {"error": f"bad call: {error}"})
                continue
            actions = host.dispatch(event, ctx)
            _reply(replies, {"actions": [encode_action(a) for a in actions]})
        else:
            _reply(replies, {"error": f"unexpected {op!r}"})


def _reply(replies: TextIO, message: dict[str, Any]) -> None:
    replies.write(json.dumps(message) + "\n")


def main() -> None:
    requests, replies = take_over_stdio()
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(levelname)s %(name)s: %(message)s",
    )
    serve(requests, replies)


if __name__ == "__main__":
    main()
