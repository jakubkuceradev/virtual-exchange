# Virtual Exchange

[![Checks](https://github.com/jakubkuceradev/virtual-exchange/actions/workflows/checks.yml/badge.svg?branch=main)](https://github.com/jakubkuceradev/virtual-exchange/actions/workflows/checks.yml)

A simulated exchange for a 24/7 online trading competition run by
[Prague Quant Club](https://praguequantclub.org/). Participants trade a
fictional asset against each other and against market-making bots, either
through a web trading interface or by writing their own bots against the public
REST and WebSocket API.

**Live demo:** <https://quant.jakubkucera.dev/>

![Trade view: price chart, order book, order form, open orders and fills](website/frontend/previews/react/desktop-trade.png)

## What it does

The repository contains three independently deployable services.

**Exchange** (`exchange/`, Python, FastAPI)

- Limit order book for one instrument with price-time priority. Each fill
  executes at the resting order's price, and orders can partially fill across
  price levels.
- `GTC` and `IOC` orders and Coinbase's default decrement-and-cancel self-trade
  prevention. Prices and sizes use exact tick and lot arithmetic, with no
  floating point.
- Funded accounts. Buys reserve cash and sells reserve inventory before
  matching. Fills settle immediately, and a command commits only after all of
  its effects validate.
- Bearer-token authentication with independent `read` and `trade` grants.
  Configuration stores only SHA-256 hashes of the tokens.
- REST endpoints for orders, balances, fills, the book and trades. WebSocket
  channels push public market data and private order updates, with sequence
  numbers and snapshots so clients can recover from gaps after reconnecting.
- Durable state. Each command is written to SQLite in one transaction before
  the response is sent, and a restart restores the exact book, including queue
  priority. Admin commands initialise, back up and restore the store.
- Market news, one-minute candles, and operator accounts with unlimited
  funding for liquidity bots.

**Website backend** (`website/backend/`, Python, FastAPI)

- Ranks participants by return on a 5-minute time-weighted mid-price mark, over
  the whole competition and over calendar weeks, months and years.
- Reads accounts from the exchange's public API only and keeps its own SQLite
  store of standings and value history.

**Participant website** (`website/frontend/`, React, TypeScript)

- Overview, Trade, Leaderboard, News and API / Account views, responsive down
  to mobile.
- Live order book, trades and candle chart. Users place and cancel orders and
  follow their own orders, fills and balances.
- The API token stays in tab memory. The browser reaches the exchange only
  through a same-origin proxy.
- Renders at most once per animation frame, and each component re-renders only
  when the data it displays changes.

The bots themselves and the price model behind them live in a separate private
repository. They connect through the same public API as participants.

## Architecture

```mermaid
flowchart LR
  browser[Browser] --> website[website image<br/>Caddy + React app]
  website -- /exchange --> exchange[Exchange<br/>matching, accounts, REST, WebSocket]
  website -- /website --> backend[Website backend<br/>rankings]
  backend -- public API --> exchange
  bots[Bots and participant code] -- REST, WebSocket --> exchange
  exchange --- db1[(SQLite)]
  backend --- db2[(SQLite)]
```

The matching engine knows nothing about balances, HTTP or storage. An
`Exchange` object wraps it and owns reservations, settlement and commits. HTTP
and WebSocket adapters sit on top of that object. The website backend and the
frontend import none of the exchange's code. They use only its published API.
The [architecture principles](wiki/architecture-principles.md) explain these
boundaries.

## Tech stack

| Area | Tools |
| --- | --- |
| Backend | Python 3.15, FastAPI, Uvicorn, SQLite, uv |
| Frontend | React 19, TypeScript, Vite, headless Mantine, CSS Modules |
| Quality | pytest, Ruff, Biome, Playwright |
| Delivery | Docker, Docker Compose, Caddy, GitHub Actions, GHCR (ARM64 images) |

## Testing

GitHub Actions runs on every push and pull request:

- `pytest`, Ruff lint and Ruff format checks for both Python projects.
- Biome, the TypeScript type check, unit tests and production builds for the
  frontend.
- Playwright browser tests on desktop and mobile layouts.
- A live acceptance suite that starts a real exchange and has two browser users
  trade with each other. It includes reconnecting and restarting the exchange.
- A Compose run of all three images that checks health, request forwarding,
  non-root users and image labels.

## Run locally

To see the website with sample data and no backend, use Node 26:

```sh
cd website/frontend
npm ci
npm run dev:mock
```

Open <http://127.0.0.1:5173/>.

To run the exchange API, install Python 3.15.2 and
[uv](https://docs.astral.sh/uv/) 0.13.7 or newer, then run from the repository
root:

```sh
uv sync --project exchange --locked
uv run --project exchange --locked uvicorn virtual_exchange.api:create_app --factory
curl http://127.0.0.1:8000/health   # {"status":"ok"}
```

Trading needs private token and allocation files and an initialised store.
[Development setup](wiki/development.md) covers trading configuration, running
the frontend against a live exchange, Docker Compose and all the checks.

## Documentation

The [project wiki](wiki/index.md) records requirements, decisions and the
current implementation. Good starting points:

- [Funded trading](wiki/trading-slice.md): reservations, settlement, REST and
  WebSocket contracts, and recovery.
- [Matching core](wiki/matching-core.md): book rules and self-trade prevention.
- [Persistence](wiki/persistence.md): durability guarantees and crash recovery.
- [Competition](wiki/competition.md): ranking metric, periods and eligibility.
- [Deployment images](wiki/deployment.md): the runtime contract of each image.
