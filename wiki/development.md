---
type: Reference
title: Development and Project Layout
---

# Development and project layout

The exchange has health and authenticated identity endpoints; the website
backend has health and the competition service. Each owns its dependencies,
tests, and image. Funded REST and WebSocket trading and rankings are implemented.
The React + TypeScript + Vite / headless Mantine frontend trades live against
the exchange through a same-origin proxy, with the fixture demo kept as a mode.

## Local setup

Install Python 3.15.2 and [uv](https://docs.astral.sh/uv/getting-started/installation/) 0.13.7 or newer.
From the project root:

```sh
uv sync --project exchange --locked
uv run --project exchange --locked uvicorn virtual_exchange.api:create_app --factory
```

The server binds to 127.0.0.1:8000. In another terminal:

```sh
curl http://127.0.0.1:8000/health
```

Expect HTTP 200 and `{"status":"ok"}`. Health reports API liveness only.
Unknown routes and generated API docs return 404. Trading/private routes require
configured allocations, credentials and an initialised store; see
[funded trading](/trading-slice.md) and [persistence](/persistence.md):

```sh
export EXCHANGE_STATE_DIR="$HOME/.local/state/virtual-exchange"   # any directory
mkdir -p "$EXCHANGE_STATE_DIR"
uv run --project exchange --locked python -m virtual_exchange.admin init-store
```

Ctrl+C stops the server. Health needs no credentials, store or private bot
repository.
Dependency installation needs network access; normal runtime does not.

Choose a different address or port with Uvicorn flags:

```sh
uv run --project exchange --locked uvicorn virtual_exchange.api:create_app --factory --host 127.0.0.1 --port 8001
```

Keep loopback binding for local development. Uvicorn reports invalid arguments
and bind failures with nonzero exit status. The exchange reads private
authentication configuration selected by EXCHANGE_AUTH_CONFIG; see [authentication](/authentication.md). No environment-file
loader is provided.

## Website frontend

Use Node 26.13.0 LTS (pinned in website/frontend/.nvmrc). From website/frontend,
run `npm ci`, then `npm run dev` (live; forwards `/exchange/*` to `EXCHANGE_URL`,
default `http://127.0.0.1:8000`) or `npm run dev:mock` (fixture demo, no backend).
Open http://127.0.0.1:5173/ and enter an exchange token on API / Account.

Two participants on separate machines can share one exchange. The operator binds
the exchange to the LAN with private configs, for example
`EXCHANGE_AUTH_CONFIG=/private/auth.json EXCHANGE_TRADING_CONFIG=/private/trading.json
uv run --project exchange --locked uvicorn virtual_exchange.api:create_app --factory
--host 0.0.0.0 --port 8000`; each participant runs
`EXCHANGE_URL=http://<operator-host>:8000 npm run dev` and opens their own
loopback URL. This is plain HTTP for a trusted local network only: no TLS or
production hosting. Two isolated browser contexts on one machine exercise the
same behavior.

`npm run check`, `npm run typecheck` and `npm test` (unit tests for decimals,
protocol, market/account reducers, session recovery and commands) run without a
browser. `npm run build:mock && npm run test:browser` runs the mock UI suite;
`npm run build && npm run test:live` starts real exchanges with synthetic
tokens behind the live preview proxy and drives two browser contexts through
trading, reconnect, and restart. CI runs both. See the
[frontend guide](../website/frontend/README.md) for ports.

## Website design preview

From the repository root, use Python's static server:

```sh
python3 -m http.server 4173 --bind 127.0.0.1 --directory website/frontend/design
```

Open http://127.0.0.1:4173/. Overview, Trade, Leaderboard, and API / Account
use fictional sample data and disposable local interactions; no backend is
needed. Reload resets the demo. Add `?scenario=no-trades#trade` to review empty
market/account observation states. Ctrl+C stops the server.

The [frontend README](../website/frontend/README.md) links desktop/mobile
screenshots and describes sample interactions and unresolved production policies.
With Node 26.13+ (see `.nvmrc`), run `node --test website/frontend/tests/demo.test.mjs` for the
focused demo-state tests. These do not establish real exchange integration.
The HTML mock state checks also run in frontend CI; screenshot review is manual.

## Website backend

The backend uses the same Python/FastAPI/Uvicorn tooling, with its own package
and environment. From the repository root:

```sh
uv sync --project website/backend --locked
uv run --project website/backend --locked uvicorn pqc_website.api:create_app --factory --port 8001
curl http://127.0.0.1:8001/health
```

GET /health returns HTTP 200 and `{"status":"ok"}` without connecting to the
exchange. Ctrl+C stops the backend. Its initializer contains no functions.

### Competition service

Rules are in [competition](/competition.md). Without `WEBSITE_STATE_DIR` the
competition routes return 503 `competition_unavailable`. To enable them:

```sh
export WEBSITE_STATE_DIR="$HOME/.local/state/pqc-website"   # any directory
mkdir -p "$WEBSITE_STATE_DIR"
uv run --project website/backend --locked python -m pqc_website.admin init-store
export WEBSITE_EXCHANGE_TOKEN_FILE=/private/observer.token  # one line: the raw token
export WEBSITE_EXCHANGE_URL=http://127.0.0.1:8000           # the default
```

The token needs only the exchange's `observe_accounts` grant
([authentication](/authentication.md)); keep its file private. The backend
never creates its store, so a missing volume fails startup instead of starting
fresh rankings, and one process holds `website.lock`. Back up while running
with `python -m pqc_website.admin backup-store DEST` (`VACUUM INTO`, one
consistent copy). Restore by stopping the backend and copying a backup to
`website.sqlite3` in an empty state directory.

The same file holds the bot registry (schema version 4: version 2 added the
registry, version 3 each bot's instrument, version 4 marks per instrument,
dropping the earlier single-instrument samples). A backend refuses a
store of an older version; stop it and run
`python -m pqc_website.admin migrate-store` once, which takes the same
single-writer lock and upgrades in place. In code (`pqc_website.data_access`), `Database` owns the
file (lock, transactions, versions, backup); `CompetitionDataStore` and
`BotRegistryStore` hold only their queries. The registry keeps, per bot, what
the user asked for (`desired`) separately from what the bot runner last
reported (`status`), and an account may want at most one bot running.

| Route | Result |
| --- | --- |
| GET /competition/leaderboard | public; `computed_at` and per period `start`, `end`, `participant_count`, `rows` of `rank`, `account_id`, `return_percent` |
| GET /competition/standings?period= | public; frozen finished periods, newest first, with `local_start` |
| GET /competition/standings/{period}/{local_start} | public; one period's frozen rows |
| GET /competition/me | caller's exchange bearer token (checked with exchange `/identity`); `value`, `funding` and per period `return_percent`, `baseline_value`, `rank` or null with `unranked_reason`, `participant_count` and `neighbourhood` (two ranks either side) |
| GET /competition/me/series | caller's `{at, value}` every 10 minutes for up to one year |

Current rankings return 503 `rankings_unavailable` before a mark exists or
when the last successful tick is over 120 s old. Frozen standings stay
available. Values are decimal strings in the quote currency.

### Participants' bots

Bot routes also need the bot runner's Redis (see the `bots` profile in
[deployment](/deployment.md)); without `WEBSITE_REDIS_URL` they return 503
`bots_unavailable`.

```sh
export WEBSITE_REDIS_URL=redis://backend@127.0.0.1:6379/0
export WEBSITE_REDIS_PASSWORD_FILE=/private/redis-backend.password  # optional
export WEBSITE_BOT_ENGINE_ID=default                                # the default
```

| Route | Result |
| --- | --- |
| GET /bots | caller's bots: `bot_id`, `name`, `created_at`, `script_sha256`, `desired`, `status`, `status_reason`, `status_at` |
| POST /bots | body `{name, source}`; registers a stopped bot (201). The source is parsed, never run; 422 `invalid_bot_name`, `invalid_strategy` (with `detail`), `strategy_too_large` (256 KiB); 409 `bot_name_taken`, `too_many_bots` (an account keeps at most 10) |
| POST /bots/{id}/start | body `{instrument_id}`, one of the exchange's `/instruments` (422 `unknown_instrument`); records `desired: running`, `status: starting` and the instrument, then sends the start command with it; 409 `account_busy` while another bot of the account is wanted running. A running bot asked to start on another instrument starts again there |
| POST /bots/{id}/stop | records `desired: stopped` (`stopping` while alive, else `stopped`), then sends the stop command |
| DELETE /bots/{id} | removes a bot whose `desired` is `stopped` (204); 409 `bot_running` otherwise. Its strategy file is deleted once no other bot uses it |

All bot routes take the caller's exchange bearer token; another account's bot
answers 404 `unknown_bot`. If Redis refuses a command the route returns 503
`bot_runner_unavailable` with the request already recorded; repeating the
request sends the command again, which the runner treats idempotently. A
background task reads `bot-runner:status` from its oldest kept entry and
applies each report unless it is older than the bot's current status.
Strategy files live in `$WEBSITE_STATE_DIR/strategies/<sha256>.py` and are
not part of `backup-store`; back that directory up alongside it.

The code is layered: `pqc_website.service` holds business logic
(`Competition`, `BotRegistry`), `pqc_website.data_access` the SQLite stores,
and `bot_runner_client` / `exchange_client` the links to other services.

## Version baseline

Reviewed against current stable releases on 2026-11-06: Python 3.15.2,
uv 0.13.7, checkout 7.0.1, setup-uv 10.3.3, and Hatchling 1.33.0. CI and the
container pin those runtime/tool versions. Direct dependency minimums reflect
current releases; uv.lock records the resolved graph.

## Checks and packaging

Always run Ruff lint and formatting, including quick iterations. Ruff TID252
also rejects all relative imports in both projects. From the root,
`uv run --project exchange --locked ruff check exchange website/backend` and
`uv run --project exchange --locked ruff format exchange website/backend` cover
both apps. Use `format --check` before committing. Keep test execution focused
when iterating quickly; configured CI provides the full checks after a push.


```sh
uv run --project exchange --locked pytest exchange/tests
uv run --project exchange --locked ruff check exchange
uv run --project exchange --locked ruff format --check exchange
uv build --project exchange

uv run --project website/backend --locked pytest website/backend/tests
uv run --project website/backend --locked ruff check website/backend
uv run --project website/backend --locked ruff format --check website/backend
uv build --project website/backend
```

To apply formatting, use `uv run --project exchange --locked ruff format exchange`. Project metadata and
check configuration live in exchange/pyproject.toml; exchange/uv.lock pins resolved dependencies.
Intentional dependency changes use `uv lock --project exchange` followed by the checks. The src
layout requires installing the package; do not add PYTHONPATH workarounds.
GitHub Actions runs the same Python checks independently for exchange/ and
website/backend/, then builds and checks both containers. Each project owns its
pyproject.toml and uv.lock. Inside either project, omit --project and use pytest,
ruff check ., and ruff format --check . as usual.

## Docker and Compose

Install Docker Engine and its Compose plugin. From the project root:

```sh
docker compose up --build --wait
curl http://127.0.0.1:8000/health
curl http://127.0.0.1:8001/health
curl http://127.0.0.1:8080/exchange/health
docker compose down
```

To change the host port on a POSIX shell:

```sh
PORT=18000 WEBSITE_BACKEND_PORT=18001 WEBSITE_PORT=18080 docker compose up --build --wait
```

Compose builds exchange/, website/backend/ and the production website image
from website/frontend/, publishing them to host loopback on ports 8000, 8001 and
8080 by default. The website forwards `/exchange/*` and `/website/*` to the
exchange and website-backend services. Each API listens on all interfaces
inside its container, runs as an unprivileged user, installs locked runtime dependencies,
and has an HTTP healthcheck. The default stack has no credentials or trading
configuration. The API mounts the named volume `exchange-state` at
`/var/lib/virtual-exchange` (`EXCHANGE_STATE_DIR`) and restarts unless stopped.
Store initialisation, backup and restore are in [persistence](/persistence.md). Optional private auth configuration uses a read-only bind mount; see [authentication](/authentication.md).
Neither health endpoint depends on the other service. Build needs
network access to registries and package sources; runtime needs no external
service. This is local scaffolding, not deployment configuration; the images'
runtime contract is in [deployment images](/deployment.md).

For Docker without Compose:

```sh
docker build -t virtual-exchange:local ./exchange
docker run --rm --name virtual-exchange-local -p 127.0.0.1:8000:8000 virtual-exchange:local
```

Stop that container from another terminal with `docker stop virtual-exchange-local`.

## Layout and ownership

| Location | Responsibility and status |
| --- | --- |
| exchange/src/virtual_exchange/api.py | FastAPI factory, health, and authenticated identity routes |
| exchange/src/virtual_exchange/types/ | Public dataclasses/enums; no imports from callable interfaces |
| exchange/src/virtual_exchange/auth.py | Configured token authentication and permission checks |
| exchange/src/virtual_exchange/exchange/service.py | Coordinated funded operations and consistent observations |
| exchange/src/virtual_exchange/market_data.py | Callable market-data interface stubs |
| exchange/tests/ | HTTP checks against the actual application |
| exchange/pyproject.toml, exchange/uv.lock | Independent Python packaging, dependencies, and tool configuration |
| exchange/Dockerfile, exchange/.dockerignore | Exchange image and build context |
| website/backend/src/pqc_website/api.py | Independent website API factory and health example |
| website/backend/tests/, pyproject.toml, uv.lock, Dockerfile | Backend-owned checks, dependencies, and image |
| website/frontend/src/, package.json, package-lock.json | React/headless Mantine views, independent npm dependencies and Vite build |
| website/frontend/e2e/ | Production browser interaction checks |
| website/frontend/design/, tests/, previews/ | Buildless HTML design preview, focused state checks, and desktop/mobile screenshots |
| website/frontend/Dockerfile, Caddyfile | Production website image: static build plus `/exchange` forwarding |
| compose.yaml, .github/workflows/ | Shared local startup, CI, and GHCR image publishing |
| wiki/ | Project knowledge and offline visual overview |

The exchange, website backend, and frontend build/run independently. The React
preview and HTML reference use fixtures; production service integration remains
pending.
See [public interfaces](/public-interfaces.md) for operations and dependency
boundaries. Funded operations and live delivery share one configured exchange
instance; run one Uvicorn worker, the store's only writer.
