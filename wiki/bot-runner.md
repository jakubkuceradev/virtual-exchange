---
type: Reference
title: Bot Runner
description: The bot-runner package's layers, the strategy contract, the session's exchange-protocol guarantees, and the engine that runs sessions on backend commands.
tags: [bots, client, websocket, redis]
---

# Bot runner

`bot-runner/` is an independent Python package (its own lockfile and tests) for
bots that trade the exchange as ordinary API clients. Decided 2026-11-27: a
strategy is only the code an author writes, callbacks that return actions, and
a separate runtime wraps it and owns everything else, because strategies will
be user-submitted and must not reach the token, the connection or the
execution internals. It imports no exchange code; it relies only on the
published REST/WebSocket contract in [funded trading](/trading-slice.md).

Naming (decided 2026-11-28): a **session** is one bot trading one account (its
connection, synchronisation, event loop and orders); the **engine** is the
process-level runtime that starts and stops sessions as the website backend
commands.

# Layers

| Package | Role | Depends on |
| --- | --- | --- |
| `bot_runner.strategy` | `BaseStrategy`, read-only `Context`, immutable `Book`, actions, records; pure | nothing |
| `bot_runner.transport` | REST client and WebSocket protocol (fragments, sequences, close codes) | strategy |
| `bot_runner.host` | `StrategyHost` interface, events, `SubprocessHost` and its worker, `InProcessHost`, strategy loader, wire codec | strategy |
| `bot_runner.session` | `Session`, its mutable book, `SessionConfig`, credential providers | all of the above |
| `bot_runner.engine` | `Engine`, Redis command source, command format | all of the above |

A session talks to its strategy only through a `StrategyHost`: `call(event,
ctx)` returns actions, or raises `HostError` when the host can no longer run
the strategy, which stops the session. Operator policy (request pacing,
cancel-on-exit) lives in `SessionConfig`, set from the engine's configuration,
not in strategies.

# Strategy workers

Decided 2026-11-28: the engine never imports or runs strategy code. Each bot's
strategy runs in its own worker process behind `SubprocessHost`:

```
engine process                              worker process (one per bot)
Session ─▶ SubprocessHost ══ pipe ══▶  worker loop ─▶ InProcessHost ─▶ strategy
```

- The worker (`python -I -m bot_runner.host.worker`) starts with an empty
  environment, in a fresh temporary directory and its own process session, so
  it sees no token, no Redis address, no other bot, and no terminal signals.
- The protocol is one JSON object per line on the worker's stdin/stdout:
  `load` (source, optional class name) → `ok` with class and timer interval;
  `call` (event, context) → actions; `stop`. Records cross as JSON decoded from
  their type annotations (decimals as strings). The worker moves the protocol
  to private descriptors first, so a strategy's `print()` or `input()` cannot
  touch it; its stderr is logged under the bot's name.
- Every request has a deadline (1 s per callback, 5 s to load, configurable). A
  worker that times out, exits or breaks the protocol is killed; the session
  stops and still cancels its open orders. A callback that raises is contained
  in the worker, as in-process. No automatic restart: the bot stays stopped
  until the next start command.
- Because the engine only awaits replies, a slow or stuck strategy cannot stall
  the WebSocket reader, pings or other bots.

This isolates strategies from the engine's memory, not from the machine: the
worker runs as the engine's OS user and could read the token directory or the
engine's `/proc` entries. Untrusted strategies need the sandbox (separate
user, nsjail, container) wrapped around the worker command, which
`SubprocessHost` accepts as a command prefix.

`InProcessHost` calls a strategy object directly. It runs inside each worker,
in `bot-runner run` (local development, debuggers work) and in tests; the
engine never uses it in its own process. `bot-runner run --subprocess` runs a
strategy in a worker exactly as the engine does.

# Instruments

Decided 2026-11-28: an exchange may list several instruments
([trading slice](/trading-slice.md#instruments)). A session trades one, named by
its start command (`instrument_id`; the first listed when absent), subscribes
to that instrument's `book:<id>` and `trades:<id>` channels, and keeps only the
account's orders and fills on that instrument, so a bot never sees, tracks or
cancels its owner's orders on another market. Balances are the instrument's
base and quote assets. The fleet file names a market for all bots
(`instrument_id`), which a bot entry may override.

# Strategy contract

A strategy subclasses `BaseStrategy`, implements `on_ob_change(book, ctx)`,
`on_trade(trade, ctx)` and `on_order(order, ctx)` (optionally `on_start`,
`on_fill`, `on_timer`, `on_reject`), and returns `Place`, `Cancel`,
`CancelAll`, a list of them, or `None`. `Context` is a frozen snapshot:
instrument, book, open orders, pending (accepted, unconfirmed) orders, balances,
account ID, time, `market_source`, and `exchange_book`, this exchange's own
book even while `book` shows a followed market. Callbacks are synchronous.

# External market data

Decided 2026-11-28: operator bots may follow another venue's market while
trading on this exchange. An engine configured with `MARKET_BOOK_STREAM` and
`MARKET_TRADES_STREAM` reads that venue's book and trades from Redis (the
[Hyperliquid data service](/hyperliquid-market-data.md)) into one shared
`ExternalMarket`. Its sessions then show strategies that market instead of the
exchange's: `ctx.book`, `on_ob_change` and `on_trade` come from it, and
`ctx.market_source` names it (`hyperliquid`). Orders, fills and balances always
come from the exchange.

- **Fallback:** while the newest external book is older than 5 s (it normally
  updates every ~0.5 s), sessions use the exchange's own book and trades, and
  return to the external market once fresh data arrives. Every switch
  delivers `on_ob_change` with the new source's book. The exchange's book is
  kept current throughout, so a fallback is immediate.
- **No mixing:** while the external market is in use, the exchange's public
  trades are not delivered, and external trades from before a switch are not
  replayed. Only the newest external book is delivered (coalesced).
- **Who:** only operator engines are configured this way; participants'
  engines see only the exchange. External trades have the venue's trade ID
  (`hyperliquid:<tid>`), the maker side derived from the aggressor side, and no
  order IDs.
- `bot-runner/examples/follow_maker.py` quotes around the followed mid and
  leaves its quotes alone while on the exchange's own book.

# Session event loop

- Events run one at a time; each event's actions execute in order (REST, paced
  to 20 requests/s by default) before the next event. With an action latency
  (engine `ACTION_LATENCY`) the session first waits a random time in that
  range; events arriving meanwhile queue and reach the strategy afterwards. A reader task drains the
  socket into a local queue, so a slow strategy never makes the exchange drop
  the connection.
- Messages received together form a batch; book updates in a batch produce one
  `on_ob_change`.
- For one commit, `on_order` runs before `on_fill`; balances include a fill
  from `on_fill` onwards.
- A callback that raises is logged and gives no actions.

# Synchronisation and recovery

Each connection subscribes to `book`, `trades`, `orders` and `fills`, builds the
book from the stream snapshot, then reads `/account/snapshot` at commit S and
skips private updates at or below S. `on_start` runs once; after every resync
`on_ob_change` runs and `on_order` reports tracked orders that changed while
disconnected. Fills missed during a disconnect are not replayed individually;
the snapshot's balances include them.

A session reconnects with jittered exponential backoff (capped at 30 s) on a
sequence gap, a heartbeat whose baselines disagree with what was received, a
changed `process_id`, an interrupted fragmented bundle, or 30 s without any
message. Close codes 4401/4403 (credentials, grants) and 1008 (protocol) stop
it instead.

# Orders

`Place` carries a fresh UUIDv4 client ID. Accepted orders stay pending until
the orders channel reports them. If a submission's outcome is unknown (network
error, timeout, 5xx), the session looks the client ID up and resubmits the same
ID only if the exchange has no such order, never a new one. Unaligned orders
are rejected locally (`not_aligned_to_increments`); exchange refusals reach
`on_reject` with the exchange's error code. Cancelling a finished order is
ignored. When a session stops it cancels every order the exchange reports
open.

# Engine

Decided 2026-11-27/28: one engine process runs a `Session` per bot, each with
its own `SessionConfig` and credentials; submitted strategies will run in
sandboxed workers behind the host interface. The bot registry belongs to the
website backend and is stored in its database; there is no manifest file,
including for operator bots. The engine does not read the registry: the
backend sends it start/stop commands. Engines reach the exchange only through
its REST/WebSocket API, never Redis (see
[inter-service communication](/architecture-principles.md)).

Commands travel through a Redis stream per engine,
`bot-runner:<engine_id>:commands` (Redis chosen over Kafka as lighter for a
low-volume control channel; Streams chosen over a desired-state hash). The
engine reads it without a consumer group: on start it reads the whole stream,
keeps the latest command per bot run and starts the bots that should run, then
applies new entries in stream order. Stream order resolves duplicate and
out-of-order commands; an identical repeated start is ignored and a changed one
restarts the bot. A failing session stops only its bot, which stays stopped
until the next start. The command format is documented in
`bot-runner/README.md`.

The engine reports each bot run's state back on one Redis stream shared by all
engines, `bot-runner:status` (decided 2026-11-28): `running` once the worker
loaded the strategy and the session synchronised with the exchange and ran
`on_start`; `failed` with a reason when it could not start or its session ended
on an error; `stopped` after a stop, a restart or engine shutdown. The latest
entry per bot run is its current state, and after an engine restart every
restarted bot reports anew. Reports are queued and retried, so a Redis outage
never holds up a bot; the stream is trimmed to about 10,000 entries. Transient
reconnects are not reported. The format is in `bot-runner/README.md`.

A start command carries the strategy's source (decided 2026-11-28): the backend
stores each registered strategy as a `.py` file with a database row, and sends
the file's text with its ID and name. The engine passes it to the bot's worker,
which writes it to its own directory and imports it; the strategy class is the
one concrete `BaseStrategy` subclass defined in that file, and none or several
are refused. Anyone able to write to the stream can still run code as the
engine's OS user until the sandbox exists.

A bot never uses its owner's token. Once [bot session grants](/authentication.md)
exist, a start command carries a signed grant that the engine redeems with its
own credential; on 401/4401 a session redeems the same grant again while it is
valid, and a refused grant stops only that bot. Until then sessions get their
token from a `CredentialProvider`: the engine reads one token file per account
ID from a local directory, so commands still carry no secret.

`bot-runner run module:Class` runs a single session from environment settings;
`bot-runner engine` runs the engine (see `bot-runner/README.md`).

# Operator fleet

Decided 2026-11-28: operator bots are listed in a fleet file
(`bot-runner/fleet/operators.toml`) and started by `bot-runner launch`, a
one-shot launcher run whenever the application starts. It writes a start
command per bot (run ID `fleet:<name>`, one account per bot) with the bot's
parameters appended to the strategy source as `PARAMS`, and stops fleet bots
no longer in the file; identical repeated starts are ignored by the engine.
Decided 2026-11-30, measured on the dev stack: the spread was over 10 ticks
half the time (median 99 ticks) because makers left a filled quote unreplaced
and requoted by cancelling, waiting for every cancel, then quoting, two action
latencies without quotes. Makers now requote incrementally in one action list
(keeping quotes already at a wanted price), also on their own fills, and
quote post-only: tick-tight makers that briefly disagreed on the fair price
were trading with each other and sweeping the top. The three tick-tight
makers ladder three levels a tick apart (0.05-0.2 BTC), requote on any move,
and use a start-command latency override (`action_latency_ms`, 10-60 ms)
while the rest keep 100-1500 ms; operator engines pace REST at 100/s
(`MAX_REQUESTS_PER_SECOND`). Measured after: median 4 ticks (0.07 bps), 1-2
ticks about 45% of the time, still over 30 ticks about 10-25% of the time
depending on volatility. Open: QCX-EUR's 0.1 EUR tick is ~0.017 bps, while
Hyperliquid's mid moves tens of ticks per update, so a spread of a few ticks
is hard to hold; a coarser tick or less taking flow would tighten it.
Decided 2026-11-30: 5 makers (`qm-*`) price off QCX-EUR's own book, leaving
out their own quotes, so they react to participants; 5 copiers (`cp-*`)
repeat random Hyperliquid trades on QCX-EUR, each copy sized to QCX-EUR's book
(at most a share of the volume within its limit) because Hyperliquid's trades
are far larger than this book can absorb. Copiers and takers also skip
trading while QCX-EUR's best price to take is more than 50 bps (default) from
Hyperliquid's mid, and a copy's limit stays in that band: a participant's bot
quoting at a seed price on an empty book was being bought at 100.5 while the
market was ~58,300.
The first fleet is 15 market makers and 15 directional takers on QCX-EUR,
following Hyperliquid with parameters generated once and edited by hand
(`bot-runner/README.md`). Decided 2026-11-29: the market should show a
1-2 tick spread like a liquid venue, so a few makers quote a spread in this
exchange's ticks (`half_spread_ticks`) and the rest in basis points for depth.
Decided 2026-11-30: the book should not be overly deep, so bps makers quote one
level and tick-tight makers two (about 18 levels a side, down from 34), and
operator bots react with a small random latency (the operators engine's
`ACTION_LATENCY`, between the strategy's decision and its orders reaching the
exchange) rather than instantly; participants' engines have none. Accounts are unlimited-funding operator accounts, so
the bots are excluded from rankings. Managing operator bots from the website
registry (admin role) remains planned; the fleet file is the source until then.

# Verification

Tests are grouped by layer under `bot-runner/tests/`; the session tests run it
against a fake exchange (real WebSocket server, mocked REST), including one
with a stuck worker; the host tests run real workers (timeouts, crashes,
`print()`, clean environment); the engine tests use real workers with
stand-in sessions, and `fakeredis`. A manual run of a single session
against the real exchange (`integration/deploy`, before the rename) covered
quoting, a fill, `kill -9` restart recovery and cancel-on-exit. The engine has
not run against a real Redis or exchange yet.

Measured 2026-11-27 (Python 3.15.2, WSL): a worker process costs 13 MB bare,
33 MB with numpy, 77 MB with pandas; the engine process 30.5 MB; a JSON
round trip over a pipe 97 µs (p50, 20-level book). One process per submitted
strategy is affordable at hackathon scale; one shared engine is preferred.

# Open questions

- The sandbox around workers, deferred to the deployment stage (decided
  2026-11-28): runtime (separate user, nsjail, gVisor, container), resource
  limits, allowed libraries, and whether workers restart automatically. Until
  then only trusted strategies may run. The worker protocol and deadlines
  exist; the limits are defaults, not agreed values.
- Limits on a worker's log output; a strategy printing in a loop floods the
  engine's logs.
- Whether the strategy layer ships as a separate participant-facing package.
- Hyperliquid's trade `side` is read as the aggressor's side (`B` bought);
  confirm against observed data. Hyperliquid's book is in its own tick and lot
  sizes; strategies align their orders to this exchange's instrument.
- Command stream retention: the engine rebuilds state from the whole stream,
  so trimming must not drop the latest command of a running bot.
- Grant renewal for long-running bots: who issues the replacement grant before
  expiry, and how it reaches a running engine.
- Engine-side action limits (order size, open orders, actions per callback).
- One instrument per session, matching one exchange per instrument.
- The package is not yet in CI or the Ruff commands in `AGENTS.md`.
