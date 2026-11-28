---
type: Decision
title: Exchange Persistence and Recovery
---

# Exchange persistence and recovery

Everything the exchange acknowledges is committed to the store before the
response or any WebSocket observation leaves the process. A process crash,
container restart or clean VM reboot recovers the exact last committed state;
an OS crash or power loss may lose the most recent commits (see
[durability level](#durability-level)). Only `process_id` and
process-scoped cursors and channel sequences start afresh. The exchange keeps
state in one SQLite file, owned by `virtual_exchange.exchange.store.Store`.

## Durable commit order

Each command builds its private candidate as before. Then `_commit`:

1. prepares the observation frames (encoding can fail, so it comes first);
2. writes the candidate's changed orders, fills, trades, touched balances and
   commit ID in one SQLite transaction (WAL, `synchronous=NORMAL`);
3. applies the candidate to memory;
4. delivers the frames, then returns the receipt.

Nothing awaits between steps 2 and 4, so cancellation cannot separate disk from
memory. News follows the same order with a single-row insert. If a durable write
fails, its outcome on disk is unknown: the exchange stops serving (503
`trading_unavailable`) and the app sends itself SIGTERM, so the supervisor
restarts it and recovery reads the truth. Memory never runs ahead of disk.

## Durability level

Decided 2026-11-14: `synchronous=NORMAL`. SQLite then syncs the WAL to disk only
at checkpoints instead of on every commit. Committed transactions survive a
process crash or SIGKILL because the WAL is already in the OS page cache; an OS
crash or power loss can roll back the commits since the last checkpoint, though
never corrupt the store. A real exchange would need `FULL`; for this practice
exchange, losing the latest few seconds after a host failure is acceptable, and
the bot quote churn made one fsync per command (about 17 per second) the
dominant disk cost.

## Memory and history

Memory holds the live book (open orders in priority order), account balances,
funding policy, channel sequences and counters. Terminal orders, fills, trades,
client IDs and news live only in the store and are read by indexed key or range,
so memory follows open orders and accounts, not history length, and history
pages cost O(page size). `MatchingEngine` keeps only open orders and an
execution counter; callers record history from each `MatchingResult`.

Each account row also records `created_at`, set once when the store first
records the account and published by `GET /accounts`. Schema version 2 added
it. Schema version 3 (2026-11-28, several instruments) stores the instrument
list, balances per account and asset in a `balances` table as exact decimals,
and each trade's instrument with a per-instrument sequence; older stores are
refused without migration (decided: only development data existed), with a
message to create a new one.

Rows store the full public record as a JSON body plus the columns used for
lookup, ordering, uniqueness and pruning, all derived from the same record in
the same statement. Balances are exact decimal strings per asset; holds are never stored.
History watermarks are per-account order and fill ordinals, the trade
sequence and the news count; all continue across restarts. Order pages select
an ordinal range, so pruned orders leave gaps and a page may be shorter than its
limit.

## Recovery and configuration

On start the exchange opens the store, takes an exclusive lock file so only one
process writes, and applies configuration in one transaction:

- an empty store records the configured instrument and every account;
- later starts keep persisted balances; only accounts new to the store get their
  configured allocation;
- accounts missing from configuration keep their state and keep trading if a
  token still authenticates;
- a changed instrument field (ID, assets, increments) or a changed funding policy
  for an existing account refuses startup with a message naming the field, and
  writes nothing.

It then rebuilds the book from open orders by acceptance priority and derives
holds with `Ledger.reconcile`, which also rejects inconsistent stored state.
Clients keep the published rule: a changed `process_id` invalidates streams,
cursors and cached observations, and they resynchronise from snapshots, which
now return persisted state.

## Store lifecycle

`EXCHANGE_STATE_DIR` names the store directory (`exchange.sqlite3` plus
`exchange.lock`). Starting with `EXCHANGE_TRADING_CONFIG` set requires it, and
the exchange never creates a store itself, so a missing volume fails startup
instead of starting a fresh competition. An operator creates an empty store once:

```sh
python -m virtual_exchange.admin init-store   # uses EXCHANGE_STATE_DIR
```

It refuses if a store exists. A new season or test environment starts from a
new empty directory. `Exchange(...)` without a store uses an ephemeral
in-memory database, for tests and embedding.

## Retention

Fills, trades, news and every order with a fill are kept indefinitely. Terminal
orders with zero fills (cancelled, IOC remainders, self-trade prevented) are
pruned 7 days after they finished; rankings need only fills and trades. After
pruning, `GET /orders/{id}` and its client-ID lookup return not-found, the order
leaves account snapshots and order pages, and its client UUID is no longer
reserved. Order watermarks keep their meaning, so pages simply skip the gap.

The app prunes at startup and then hourly, in batches of 5,000 rows, each
under the command lock, so commands interleave. Pruning creates no commit and
no observation. A failed batch changes nothing visible and is retried at the
next run; SQLite reuses the freed pages, so no vacuum is needed.

## Containers, backup and restore

The image sets `EXCHANGE_STATE_DIR=/var/lib/virtual-exchange`, and Compose
mounts the named volume `exchange-state` there. All exchange state lives in
that volume and nothing else does, so replacing or rebuilding the image leaves
it untouched. The API service uses `restart: unless-stopped`, so the fail-stop
path restarts it into recovery. With a trading configuration
mounted (see [development](/development.md)):

```sh
# once, before the first start
docker compose run --rm --no-deps api python -m virtual_exchange.admin init-store

# backup while trading runs: one consistent committed state (VACUUM INTO)
docker compose exec api python -m virtual_exchange.admin backup-store /tmp/exchange-backup.sqlite3
docker compose cp api:/tmp/exchange-backup.sqlite3 ./exchange-backup.sqlite3
docker compose exec api rm /tmp/exchange-backup.sqlite3

# restore: the exchange must be stopped
docker compose stop api
docker compose run --rm --no-deps -v "$PWD/exchange-backup.sqlite3:/restore.sqlite3:ro" \
  api python -m virtual_exchange.admin restore-store /restore.sqlite3
docker compose start api
```

`backup-store` reads one snapshot; WAL readers never block the writer. The
destination must not exist and should leave the volume. `restore-store` checks
the backup's integrity and schema, takes the single-writer lock (so it fails
while the exchange runs), and removes the old WAL so it cannot replay onto the
copy. It then replaces the file atomically. Clients see a new `process_id` and
resynchronise to the restored state. Scheduling, retention and off-VM copies of
backups are up to the operator.

To start over (new season, test environment), remove the volume with
`docker compose down -v` or `docker volume rm`, then run `init-store` again.

## Open items

- **Account snapshot size.** `GET /account/snapshot` still lists every retained
  order of the account, now read from SQLite under the command lock. That keeps
  the website's recovery contract, but a bot account with days of cancelled
  orders makes a large snapshot. Revisit (for example open orders only, with
  history from `GET /orders`) if bots call it.

## Verification

`exchange/tests/test_persistence.py` covers SIGKILL recovery of every observable
(balances, holds, open orders and priority, fills, trades, news, client IDs),
crash trials at random points and at every commit stage (before the write,
inside the transaction, after COMMIT, before delivery) with acknowledgement,
atomicity and conservation checks, queue priority, restart identity and
counters, configuration rules with an unchanged store on refusal, the explicit
lifecycle and single-writer lock, fail-stop on a write error, retention
(including paging across pruned gaps and multiple batches), and a backup drill
that restores backups taken under load to committed prefixes.
`exchange/tests/persistence_harness.py` is the crash child; set
`PERSISTENCE_TRIALS=1000` for the full acceptance run (CI runs 25).
