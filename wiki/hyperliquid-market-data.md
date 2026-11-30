---
type: Decision
title: Hyperliquid Market Data Ingestion
description: Which Hyperliquid WebSocket channels feed the data service, what they contain, and how the rebuilt order book is checked.
tags: [market-data, hyperliquid, data-service]
---

# Hyperliquid market data ingestion

The data service (`data/`) copies Hyperliquid mainnet BTC market data into
Redis streams. The 20-level order book comes from the `l2` diff channel and is
checked against `l2Book` snapshots on the same connection. Neither channel has
per-order (L3) events. Each level shows only the total size after an update,
so cancels and fills cannot be told apart, and queue position is unknown.

# Channel facts (observed 2026-11-22)

| Subscription | Cadence | Depth per side | Order count `n` |
|---|---|---|---|
| `l2Book` | ~10 s | 20 | yes |
| `l2Book` with `fast: true` | ~0.5 s | 5 | yes |
| `l2` | snapshot, then a diff every ~0.5 s | 20 | snapshot only |

- `l2` takes the coin as `c`, not `coin`. The server rejects `coin` for this
  channel.
- Diffs arrive base64-encoded and raw-DEFLATE-compressed under `c`. The
  uncompressed form `u` was never observed.
- In a diff, `l` gives absolute level sizes, not increments. `r` gives indexes
  of removed levels in the previous book, in no consistent order. A level that
  leaves the top 20 is also removed through `r`.
- Every `l2Book` timestamp matched an `l2` diff, and the book rebuilt from
  diffs equalled the snapshot exactly.

# Decision

`OrderBookDeltaStream` writes to `hyperliquid_ob_snapshot_fast`. It subscribes to
`l2` and, without `fast`, to `l2Book`. It applies each diff and writes the
full rebuilt book for every update, about every 0.5 s:
`{coin, time, bids: {px: sz}, asks: {px: sz}}`, 20 levels per side, best
price first. Records have no `n`.

Diffs have no sequence numbers, so the stream checks each `l2Book` snapshot
against its rebuilt book at the same time. On a mismatch it logs an error,
rebuilds from the snapshot, replays the later diffs, and writes the corrected
book again under the latest time. That entry supersedes the earlier one.

`OrderBookSnapshotStream` (`hyperliquid_ob_snapshot`) uses `l2Book` with
`fast`, so it carries only 5 levels per side.

Since 2026-11-28 the service connects to Redis over TCP as its own ACL user
(`REDIS_URL`, `REDIS_PASSWORD_FILE`, like the other services), reconnects to
Hyperliquid with backoff (2 s doubling to 30 s, reset once a connection
delivered data; a new connection starts from a fresh `l2` snapshot), and trims
each stream to roughly 10,000 entries. `data` runs the rebuilt book
(`hyperliquid_ob_snapshot_fast`) and trades (`hyperliquid_trades`); the 5-level
`OrderBookSnapshotStream` exists but is not run. Decided 2026-11-30: trades
arrive in batches, so they are written at least 0.2 s apart for a continuous
tape (`time` keeps Hyperliquid's execution time); at most 50 wait, beyond
which the oldest are dropped. Measured 2026-11-29/30 before that change: a
book entry every ~0.54 s (p10 0.44, p90 0.62), trades at 1.7-10 per second in
bursts. Consumers: operator bot
engines, which follow this market ([external market data](/bot-runner.md)).

# Open questions

- Whether other coins or a synthetic generator replace or add to BTC.

# Citations

- https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/websocket/subscriptions
- `data/src/data/streams/orderbooks.py`
