---
type: Reference
title: Deployment Images
description: What the exchange, website-backend, website, bot-runner and data images expect at runtime, the /exchange forwarding rule, Redis for bots, and how images are published.
tags: [deployment, containers]
---

# Deployment images

This repository builds five images and owns their runtime
contract. Where and how they run is the operator's concern and lives in the
operator's private infrastructure repository, not here.

## Image contract

All images run as UID/GID 10001, have a Docker health check, carry the OCI
`source` label (published images also `revision`), and contain **no
configuration**: no tokens, allocations, hostnames or other deployment values.
That is why their GHCR packages may be public.

| Image | Listens | Health | Runtime input | State volume |
| --- | --- | --- | --- | --- |
| `exchange` | 8000 | `GET /health` | `EXCHANGE_AUTH_CONFIG`, `EXCHANGE_TRADING_CONFIG` | `/var/lib/virtual-exchange` (`EXCHANGE_STATE_DIR`, set by the image) |
| `website-backend` | 8000 | `GET /health` | `WEBSITE_STATE_DIR`, `WEBSITE_EXCHANGE_TOKEN_FILE`, `WEBSITE_EXCHANGE_URL`; bots: `WEBSITE_REDIS_URL`, `WEBSITE_REDIS_PASSWORD_FILE`, `WEBSITE_BOT_ENGINE_ID` | `/var/lib/virtual-exchange-website` when `WEBSITE_STATE_DIR` points there |
| `website` | 8080 | `GET /healthz` (website only) | `EXCHANGE_UPSTREAM`, `WEBSITE_BACKEND_UPSTREAM` (both required) | none |
| `bot-runner` | none | heartbeat file fresh within 30 s | `EXCHANGE_URL`, `REDIS_URL` (names the ACL user), `REDIS_PASSWORD_FILE`, `BOT_TOKENS_DIR`, `ENGINE_ID`; operator engines also `MARKET_BOOK_STREAM`, `MARKET_TRADES_STREAM`, optionally `ACTION_LATENCY` (ms, `MIN-MAX`) and `MAX_REQUESTS_PER_SECOND` (default 20) | none |
| `data` | none | heartbeat file fresh within 30 s (a record arrived) | `REDIS_URL` (names the ACL user), `REDIS_PASSWORD_FILE`, optional `DATA_COIN` | none |

- **exchange:** each variable names a JSON file
  ([authentication](/authentication.md), [funded trading](/trading-slice.md))
  that must be readable by UID 10001; mount it read-only. Without
  `EXCHANGE_AUTH_CONFIG` no token authenticates; without
  `EXCHANGE_TRADING_CONFIG` trading routes are unavailable. With a trading
  configuration, the exchange needs an initialised store in its state volume
  (`python -m virtual_exchange.admin init-store`, once) and refuses to start
  without one. Configuration only seeds a store: later starts keep persisted
  balances, give new accounts their allocation, and refuse a changed instrument
  or a changed funding policy of an existing account. A new container
  recovers the market; only `process_id` changes. A failed store write stops
  the process, so run it with a restart policy
  ([persistence](/persistence.md)).
- **website-backend:** without `WEBSITE_STATE_DIR` it serves health only and
  the competition routes return 503. With it, the backend needs an initialised
  store (`python -m pqc_website.admin init-store`, once), a file holding a token
  with the exchange's `observe_accounts` grant, and the exchange URL
  ([competition](/competition.md), [development](/development.md#competition-service)).
- **website:** Caddy serves the default live frontend build (`npm run build`,
  never mock mode) and forwards `/exchange/*` to `EXCHANGE_UPSTREAM` and
  `/website/*` to `WEBSITE_BACKEND_UPSTREAM` (`host:port`). The container
  refuses to start without both. Upstream names are resolved on every dial, so
  recreating either container is safe.
  Hashed assets are cached immutably; `index.html` is `no-cache`. Caddy was
  chosen for WebSocket pass-through without short idle timeouts or buffering
  and for easy non-root operation.
- **bot-runner:** runs the engine (`bot-runner engine`); see
  [bot runner](/bot-runner.md). It needs the exchange, Redis, the password of
  its Redis ACL user as a file, and one exchange token file per bot account in
  `BOT_TOKENS_DIR` (until bot session grants exist), all readable by UID 10001.

## Redis for bots

The website backend and bot engines talk through Redis on an internal network
([inter-service communication](/architecture-principles.md)). The root
`compose.yaml` runs Redis and the bot-runner under the `bots` profile, so the
default stack and the CI container check are unchanged:

- `redis` (pinned official image) joins only the internal network `bus`, which
  has no published ports and which the exchange does not join.
  `redis/start.sh` builds the ACL users `backend`, `engine-default`,
  `engine-operators` (its own commands, plus reading `hyperliquid_*`), `data`
  (appending to `hyperliquid_*` only), `launcher` (reading and appending
  `bot-runner:operators:commands` only) and `health` from SHA-256 digests of the
  password files, refuses an empty one,
  and disables the default user; `redis/redis.conf` keeps an append-only file
  in the `redis-data` volume.
- `bot-runner` joins `default` (to reach the exchange) and `bus`.
- `data` (also `bots` profile) joins `default` (to reach Hyperliquid) and `bus`,
  and writes the [Hyperliquid streams](/hyperliquid-market-data.md).
- The base `website-backend` stays unconfigured (health only), so CI is
  unchanged. `compose.dev.yaml` is the configured local stack: it gives the
  exchange auth and trading configuration, and the backend a state volume, the
  observer token, the `bus` network and the `redis-backend-password` secret
  (ACL user `backend`). `dev/secrets.sh` creates everything it needs under
  `.secrets/` (ignored by git): the Redis passwords, exchange tokens for `alice`,
  `bob` and the observer, `auth.json`, `trading.json`, and
  `.secrets/bot-tokens/<account_id>` for the engine. The steps (init both
  stores once, then `up`) are at the top of `compose.dev.yaml`.
- The dev exchange lists `QC-EUR` and `QCX-EUR` (configuration version 2).
  `alice` and `bob` start with EUR, QC and QCX; the operator account `mm-1`
  and the fleet accounts `mm-01`..`mm-15`, `tk-01`..`tk-15`, `qm-01`..`qm-05`,
  `cp-01`..`cp-05` have unlimited
  funding. The dev stack also runs the `bot-runner-operators` engine
  (`ENGINE_ID=operators`) against that exchange, whose bots follow
  Hyperliquid and send their orders 100-1500 ms late (`ACTION_LATENCY`, the tick-tight makers
  10-60 ms) at up to 100 requests/s each (`MAX_REQUESTS_PER_SECOND`), and `bot-launcher`, a one-shot `bot-runner launch` of
  `bot-runner/fleet/operators.toml` (mounted read-only, fleet on `QCX-EUR`) on
  every `up`. Until operator bots are managed in the website registry,
  `dev/operator-bot.sh start mm-1 bot-runner/examples/follow_maker.py` starts
  one on `QCX-EUR` through the backend's Redis user, as the backend would.

A real deployment supplies its own secrets with restrictive permissions and
adds an ACL user per additional engine ID.

## Forwarding paths

| Path | Destination |
| --- | --- |
| `/exchange/<path>` (HTTP and WebSocket) | exchange `/<path>`; prefix stripped, so `/exchange/ws` → `/ws` |
| `/website/<path>` | website backend `/<path>`, prefix stripped |
| anything else | static frontend build (hash routing; no fallback needed) |

The Vite dev/preview proxy ([public interfaces](/public-interfaces.md)) and the
website image's `website/frontend/Caddyfile` apply the same rules, so the
frontend behaves identically locally and deployed. Scripts and bots use the same
paths on the public origin; the services themselves stay unprefixed. Changing a
prefix means changing both proxies together.

## Publishing and checks

`.github/workflows/publish.yml` builds `linux/arm64` images to
`ghcr.io/jakubkuceradev/virtual-exchange/<image>`, each image whose build
context has a Dockerfile at the commit. A push to `main` publishes `:main` and
`:<full-sha>`; a manual run from another branch publishes `:<branch-slug>` and
`:<full-sha>` and never moves `:main`. The moving tag is retagged for all images
only after every build succeeded. A full SHA pins or rolls back a deployment.

The `container` job in Checks builds all three from source through the root
`compose.yaml` and verifies health, non-root users, labels, and that the website
serves the frontend and forwards `/exchange/health` and `/website/health` with
the prefix stripped. It runs without trading configuration, so no store is
needed.
