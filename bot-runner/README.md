# bot-runner

Strategies and the runtime that trades them on the Virtual Exchange. A strategy
only implements callbacks and returns actions; an engine around it owns the
connection, synchronisation, reconnects, retry-safe order submission and
request pacing. Strategy code never sees the token or the connection.

```python
from bot_runner.strategy import BaseStrategy, Place, Side


class Bot(BaseStrategy):
    def on_ob_change(self, book, ctx):  # coalesced book changes
        ...

    def on_trade(self, trade, ctx):  # public trades
        ...

    def on_order(self, order, ctx):  # own order updates
        if not ctx.open_orders and ctx.book.mid is not None:
            bid = ctx.instrument.align_price(ctx.book.mid - 1, Side.BUY)
            return Place(Side.BUY, bid, ctx.instrument.quantity_increment)
```

Callbacks return a `Place`, `Cancel` or `CancelAll`, a list of them, or `None`.
Optional callbacks: `on_start`, `on_fill`, `on_timer` (set `timer_interval`)
and `on_reject`. Every callback gets a read-only `Context`: `book`,
`open_orders`, `pending`, `balances`, `instrument`, `account_id`, `now`,
`market_source`, and `exchange_book` (this exchange's own book, also while
`book` shows a followed market).

## Layers

| Package | Role | Depends on |
| --- | --- | --- |
| `bot_runner.strategy` | What strategy authors import: `BaseStrategy`, `Context`, `Book`, actions, records. Pure, no I/O. | — |
| `bot_runner.transport` | Exchange REST client and WebSocket protocol (fragments, sequences, close codes). | strategy |
| `bot_runner.host` | Boundary a session calls a strategy through: `StrategyHost`, events, `SubprocessHost` (worker process, JSON over pipes), `InProcessHost`, strategy loader. | strategy |
| `bot_runner.session` | One bot trading one account: `Session`, its mutable book, `SessionConfig` (rate limit, cancel-on-exit), credential providers. | all above |
| `bot_runner.engine` | Runs one session per bot as the website backend commands through Redis: `Engine`, commands, command source. | all above |

```
engine process                              worker process (one per bot)
Session ─▶ SubprocessHost ══ pipe ══▶  worker loop ─▶ InProcessHost ─▶ strategy
```

The engine runs every strategy in its own worker process
(`python -I -m bot_runner.host.worker`, empty environment, fresh directory) and
never imports strategy code itself. Each callback is one JSON request and reply
with a deadline; a worker that is too slow, crashes or breaks the protocol is
killed and stops only its bot. The worker runs as the engine's OS user, so it is
not yet a sandbox: a sandbox (separate user, nsjail, container) must wrap the
worker command before untrusted strategies run. `InProcessHost` is for trusted
code: `bot-runner run`, tests, and inside each worker.

## Running one bot

```sh
uv sync
EXCHANGE_URL=http://127.0.0.1:8000 BOT_TOKEN_FILE=/private/bot.token \
  uv run bot-runner run --path examples market_maker:MarketMaker
```

| Variable | Meaning |
| --- | --- |
| `EXCHANGE_URL` | REST base URL; the WebSocket is `<base>/ws` (`https://site/exchange` works) |
| `BOT_TOKEN` / `BOT_TOKEN_FILE` | Bearer token with `read` and `trade` |
| `INSTRUMENT_ID` | Optional; the instrument to trade (default: the first the exchange lists); refused if not listed |
| `LOG_LEVEL` | `INFO` by default |

SIGINT/SIGTERM stop the session and cancel its open orders (`cancel_on_exit`).
The strategy runs in this process, so debuggers and tracebacks work directly.
Add `--subprocess` (and optionally `--callback-timeout SECONDS`, default 1) to
run it in a worker exactly as the engine will, which catches strategies that
depend on object identity or take too long. A strategy run that way can import
only installed packages, not other files next to it.

## Running the engine

```sh
EXCHANGE_URL=http://exchange:8000 REDIS_URL=redis://engine-default@redis:6379/0 \
REDIS_PASSWORD_FILE=/run/secrets/redis-engine-password \
BOT_TOKENS_DIR=/private/tokens uv run bot-runner engine
```

The engine reads the Redis stream `bot-runner:<ENGINE_ID>:commands` (default
`ENGINE_ID` is `default`). Each entry has one field, `command`, holding JSON:

```json
{"type": "start", "bot_run_id": "r1", "account_id": "a1", "instrument_id": "ABC-USD",
 "strategy": {"id": "s1", "name": "Market maker", "source": "<the .py file's text>"}}
{"type": "stop", "bot_run_id": "r1"}
```

- `instrument_id` and `action_latency_ms` (`[min, max]` milliseconds, replacing
  the engine's `ACTION_LATENCY` for this bot) are optional; the backend sends
  neither latency nor anything else that speeds a participant's bot up.
- On start the engine reads the whole stream and runs the bots whose latest
  command is a start; afterwards it applies new entries in order.
- A repeated identical start is ignored; a start with different code, account or
  instrument restarts the bot. A failing bot stops alone until the next start.
- Each bot's worker writes the source to its own directory and imports it; the
  strategy class is the one concrete `BaseStrategy` subclass defined in the
  file, and none or several are refused.
- Until bot session grants exist, each account's token is read from
  `BOT_TOKENS_DIR/<account_id>`; commands carry no secrets.

The engine reports each bot run's state to the Redis stream `bot-runner:status`
(shared by all engines). Each entry has one field, `status`, holding JSON:

```json
{"bot_run_id": "r1", "state": "running", "reason": null, "engine_id": "default",
 "at": "2026-11-28T10:00:00+00:00"}
```

- `running`: the worker loaded the strategy, the session synchronised with the
  exchange and `on_start` ran; the bot is trading.
- `failed`: it could not start (refused code, missing token, worker failure) or
  its session ended on an error; `reason` says why. It stays down until the
  next start.
- `stopped`: a stop command, a restart with new settings, or engine shutdown.

The latest entry for a bot run is its current state. Reports are queued and
retried, so a Redis outage never holds up a bot.

| Variable | Meaning |
| --- | --- |
| `REDIS_URL` | Redis URL naming the engine's ACL user, e.g. `redis://engine-default@redis:6379/0`; no password in it |
| `REDIS_PASSWORD_FILE` | File holding that user's Redis password |
| `BOT_TOKENS_DIR` | Directory with one token file per account ID |
| `ENGINE_ID` | Optional; selects the command stream |
| `CALLBACK_TIMEOUT` | Optional; seconds a strategy may take per callback (default 1) |
| `MAX_REQUESTS_PER_SECOND` | Optional; REST requests per second per bot (default 20, `0` unpaced). Operator engines raise it so a maker's cancel-and-requote lands at once |
| `ACTION_LATENCY` | Optional; milliseconds, `MIN-MAX` or one value: each bot waits a random time in this range before sending an event's orders and cancels (operator engines; unset sends them at once) |
| `MARKET_BOOK_STREAM`, `MARKET_TRADES_STREAM` | Optional, together; Redis streams of another venue's book and trades (the `data` service's `hyperliquid_ob_snapshot_fast` and `hyperliquid_trades`). Strategies then see that market while it is fresh and the exchange's own otherwise |
| `MARKET_SOURCE` | Optional; names that venue in `ctx.market_source` (default `hyperliquid`) |
| `ENGINE_HEARTBEAT_FILE` | Optional; touched every 5 s while the engine runs (the image sets it and checks it for health) |

The `Dockerfile` builds the engine image the same way as the other services:
UID 10001, no configuration inside, `bot-runner engine` as its command, healthy
while the heartbeat file is fresh.

SIGINT/SIGTERM stop every session, each cancelling its open orders.
Behaviour and guarantees: [wiki/bot-runner.md](../wiki/bot-runner.md).

## Operator fleet

`bot-runner launch fleet/operators.toml` starts the operator bots listed in a
fleet file once and exits; the dev stack runs it on every start. Each entry
names a bot (run ID `fleet:<name>`), its account, a strategy file and its
parameters, which the launcher appends to the strategy's source as
`PARAMS = {...}`. The engine ignores an identical repeated start, so
relaunching changes only edited bots; fleet bots removed from the file are
stopped. Settings: `REDIS_URL` (an ACL user allowed to read and write the
engine's command stream) and `REDIS_PASSWORD_FILE`.

`fleet/operators.toml` runs 15 market makers (`fleet/strategies/market_maker.py`:
levels around the followed mid or microprice, the first `half_spread_bps` or
`half_spread_ticks` away, inventory skew, position cap, requote on a move or
age) and 15 directional takers (`fleet/strategies/taker.py`:
momentum or mean reversion on fast/slow averages of the followed mid,
immediate-or-cancel orders through the followed best price, position cap,
cooldown), each on its own unlimited-funding account (`mm-01`..`mm-15`,
`tk-01`..`tk-15`) on QCX-EUR (the file's `instrument_id`; a bot entry may
name another). Both trade only while following
Hyperliquid; on the exchange's own book the makers leave their quotes and the
takers pause. Makers quoting in bps show one level each. The three
tick-tight makers (`mm-04`, `mm-10`, `mm-13`) hold the spread: three levels a
tick apart (`level_step_ticks`) of 0.05-0.2 BTC, a 1 BTC position limit,
requoting on any move (`requote_bps = 0`), and their own
`action_latency_ms = [10, 60]` instead of the engine's 100-1500 ms. Makers
requote incrementally (keep quotes already at a wanted price, cancel the
rest, place what is missing, in one go), also on their own fills, and quote
post-only: a ladder that would reach someone else's quote is held a tick
behind it and re-evaluated on every refresh until it no longer is.

Two more groups trade QCX-EUR: 5 makers `qm-01`..`qm-05` on the same strategy
with `reference = "exchange"`, priced off QCX-EUR's own book (others' quotes,
not their own) and quoting whichever market the engine follows; and 5
copiers `cp-01`..`cp-05` (`fleet/strategies/copier.py`), which repeat each
Hyperliquid trade with probability `probability` as an immediate-or-cancel
order on the aggressor's side. A copy is sized to QCX-EUR's book, not the
followed trade: at most `book_share` of the volume resting within its limit
price and `max_size`, skipped when that is under `min_size` or would pass
`max_position`. Price cap: copiers and takers skip a trade while QCX-EUR's
best price on the side they would take is more than `max_deviation_bps`
(default 50) from Hyperliquid's mid, and a copy's limit stays inside that
band, so a stray quote (such as a bot quoting at a seed price) is never
taken.

## Checks

```sh
uv run --locked ruff check . && uv run --locked ruff format --check .
uv run --locked pytest
```
