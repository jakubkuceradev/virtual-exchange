# data

Copies Hyperliquid mainnet market data into Redis streams, for bots that
follow an external market ([wiki](../wiki/hyperliquid-market-data.md)).

| Stream | Record (msgpack, field `data`) |
| --- | --- |
| `hyperliquid_ob_snapshot_fast` | the 20-level book rebuilt from `l2` diffs and checked against `l2Book`, about every 0.5 s: `{coin, time, bids: {px: sz}, asks: {px: sz}}`, best price first |
| `hyperliquid_trades` | one entry per trade: `{side, px, sz, hash, tid, time}`; `side` is the aggressor's (`B` bought, `A` sold). Trades of a batch are written 0.2 s apart (`TRADE_SPACING`); past 50 waiting the oldest are dropped |

Each stream keeps roughly the newest 10 000 entries. A dropped connection is
retried with backoff (2 s doubling to 30 s); the new connection starts from a
fresh snapshot.

```sh
uv run --project data --locked data          # needs REDIS_URL
uv run --project data --locked pytest -q
```

| Variable | Meaning |
| --- | --- |
| `REDIS_URL` | Redis to write to, naming the ACL user (default `redis://127.0.0.1:6379/0`) |
| `REDIS_PASSWORD_FILE` | Optional; a file holding that user's password |
| `DATA_COIN` | Hyperliquid coin (default `BTC`) |
| `DATA_HEARTBEAT_FILE` | Touched after every record, for the container health check |
| `LOG_LEVEL` | Default `INFO` |
