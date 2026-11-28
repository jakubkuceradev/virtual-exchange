"""Durable exchange state in one SQLite file; the only owner of retained history.

The exchange writes each command's complete changes in one transaction and
keeps only the live book, balances and counters in memory. Rows carry the full
public record as a JSON body plus the columns that queries and constraints use;
every column is derived from the same record in the same statement.
"""

import fcntl
import json
import os
import shutil
import sqlite3
import tempfile
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, fields
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from virtual_exchange.exchange.configuration import TradingConfigurationError
from virtual_exchange.types import (
    Fill,
    Funding,
    Instrument,
    Liquidity,
    NewsItem,
    OrderSide,
    OrderSnapshot,
    OrderStatus,
    TimeInForce,
    Trade,
)

FILENAME = "exchange.sqlite3"
LOCK_FILENAME = "exchange.lock"
SCHEMA_VERSION = 3
_TERMINAL = frozenset({OrderStatus.FILLED, OrderStatus.CANCELLED})

_SCHEMA = f"""
BEGIN;
CREATE TABLE state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    instruments TEXT,  -- JSON list, in configuration order
    commit_id INTEGER NOT NULL
);
INSERT INTO state VALUES (1, NULL, 0);
CREATE TABLE accounts (
    account_id TEXT PRIMARY KEY,
    funding TEXT NOT NULL,
    created_at TEXT NOT NULL,
    order_count INTEGER NOT NULL DEFAULT 0,
    fill_count INTEGER NOT NULL DEFAULT 0
) WITHOUT ROWID;
CREATE TABLE orders (
    order_id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    account_seq INTEGER NOT NULL,
    priority INTEGER NOT NULL,
    client_order_id TEXT,
    filled INTEGER NOT NULL,
    terminal_at REAL,
    body TEXT NOT NULL,
    UNIQUE (account_id, account_seq),
    UNIQUE (account_id, client_order_id)
);
CREATE INDEX orders_open ON orders (priority) WHERE terminal_at IS NULL;
CREATE INDEX orders_prunable ON orders (terminal_at)
    WHERE terminal_at IS NOT NULL AND filled = 0;
CREATE TABLE fills (
    account_id TEXT NOT NULL,
    account_seq INTEGER NOT NULL,
    body TEXT NOT NULL,
    PRIMARY KEY (account_id, account_seq)
) WITHOUT ROWID;
-- Exact decimal amounts: an asset's integer unit may shrink when an instrument
-- is added, so stored integers would change meaning.
CREATE TABLE balances (
    account_id TEXT NOT NULL,
    asset TEXT NOT NULL,
    amount TEXT NOT NULL,
    PRIMARY KEY (account_id, asset)
) WITHOUT ROWID;
-- seq is the trade ID, shared by all instruments; instrument_seq numbers one
-- instrument's trades for paging and candles.
CREATE TABLE trades (
    seq INTEGER PRIMARY KEY,
    instrument_id TEXT NOT NULL,
    instrument_seq INTEGER NOT NULL,
    body TEXT NOT NULL,
    UNIQUE (instrument_id, instrument_seq)
);
CREATE TABLE news (seq INTEGER PRIMARY KEY, body TEXT NOT NULL);
PRAGMA user_version = {SCHEMA_VERSION};
COMMIT;
"""


class StoreError(RuntimeError):
    """The store is missing, locked, incompatible, or failed to write."""


class StoreConflict(TradingConfigurationError):
    """Configuration conflicts with persisted state; nothing was written."""


@dataclass(frozen=True, slots=True)
class Recovered:
    """Everything memory needs after startup; history stays in the store."""

    commit_id: int
    #: Balances by asset, funding policy and creation time, per account.
    accounts: dict[str, tuple[dict[str, Decimal], Funding, datetime]]
    open_orders: tuple[OrderSnapshot, ...]
    #: Trades so far: the newest trade ID, and the count per instrument.
    executions: int
    trades: dict[str, int]
    news: int


def _plain(value):
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, tuple):
        return [_plain(item) for item in value]
    return value


def _encode(record) -> str:
    return json.dumps(
        {field.name: _plain(getattr(record, field.name)) for field in fields(record)},
        separators=(",", ":"),
    )


def _optional(convert: Callable) -> Callable:
    return lambda value: None if value is None else convert(value)


_DECIMAL_FIELDS = {
    "quantity",
    "filled_quantity",
    "remaining_quantity",
    "cancelled_quantity",
    "prevented_quantity",
    "price",
}
_CONVERTERS: dict[str, Callable] = {
    **dict.fromkeys(_DECIMAL_FIELDS, Decimal),
    "limit_price": _optional(Decimal),
    "accepted_at": datetime.fromisoformat,
    "executed_at": datetime.fromisoformat,
    "published_at": datetime.fromisoformat,
    "event_at": _optional(datetime.fromisoformat),
    "side": OrderSide,
    "status": OrderStatus,
    "time_in_force": TimeInForce,
    "liquidity": Liquidity,
    "instrument_ids": tuple,
}


def _decode[T](kind: type[T], body: str) -> T:
    values = json.loads(body)
    return kind(
        **{
            name: _CONVERTERS.get(name, lambda value: value)(value)
            for name, value in values.items()
        }
    )


def _instruments(body: str) -> tuple[Instrument, ...]:
    return tuple(
        Instrument(
            **{
                **values,
                "price_increment": Decimal(values["price_increment"]),
                "quantity_increment": Decimal(values["quantity_increment"]),
            }
        )
        for values in json.loads(body)
    )


class Store:
    """Own one exchange's SQLite file; a single exchange process writes it.

    The exchange lock serializes every call, so one connection may move between
    the threads a server or test client runs the event loop on.
    """

    def __init__(self, connection: sqlite3.Connection, lock: int | None = None):
        self._db = connection
        self._lock = lock

    @staticmethod
    def path(directory: str | Path) -> Path:
        return Path(directory) / FILENAME

    @classmethod
    def create(cls, directory: str | Path) -> Path:
        """Initialise an empty store; an operator action, never automatic."""
        path = cls.path(directory)
        try:
            path.open("xb").close()
        except FileExistsError:
            raise StoreError(f"An exchange store already exists at {path}") from None
        except OSError as error:
            raise StoreError(f"Cannot create the exchange store: {error}") from None
        connection = sqlite3.connect(path, autocommit=True)
        try:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(_SCHEMA)
        finally:
            connection.close()
        return path

    @classmethod
    def open(cls, directory: str | Path) -> Store:
        """Open an initialised store and take the single-writer lock."""
        path = cls.path(directory)
        if not path.is_file():
            raise StoreError(
                f"No exchange store at {path}; initialise one with "
                "`python -m virtual_exchange.admin init-store`"
            )
        lock = cls._take_lock(Path(directory))
        try:
            connection = sqlite3.connect(
                f"{path.resolve().as_uri()}?mode=rw",
                uri=True,
                autocommit=True,
                check_same_thread=False,
            )
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version != SCHEMA_VERSION:
                connection.close()
                advice = (
                    "; older stores are not migrated: create a new one with "
                    "`python -m virtual_exchange.admin init-store`"
                    if version < SCHEMA_VERSION
                    else ""
                )
                raise StoreError(
                    f"The exchange store at {path} has schema version {version}; "
                    f"this exchange needs version {SCHEMA_VERSION}{advice}"
                )
            connection.execute("PRAGMA journal_mode = WAL")
            # NORMAL syncs the WAL only at checkpoints. A process crash loses
            # nothing; an OS crash or power loss may lose the latest commits.
            # Accepted for this exchange to avoid one fsync per command.
            connection.execute("PRAGMA synchronous = NORMAL")
            connection.execute("PRAGMA busy_timeout = 5000")
        except BaseException:
            os.close(lock)
            raise
        return cls(connection, lock)

    @classmethod
    def backup(cls, directory: str | Path, destination: str | Path) -> None:
        """Copy one committed state while the exchange keeps trading.

        VACUUM INTO reads a single consistent snapshot; in WAL mode a reader
        never blocks the writer. The destination must not exist.
        """
        destination = Path(destination)
        if destination.exists():
            raise StoreError(f"Backup destination {destination} already exists")
        connection = cls._read_only(cls.path(directory))
        try:
            connection.execute("VACUUM INTO ?", (str(destination),))
        finally:
            connection.close()

    @classmethod
    def restore(cls, directory: str | Path, source: str | Path) -> None:
        """Replace the store with a backup while no exchange is running.

        Taking the single-writer lock proves the exchange is stopped. The stale
        WAL is removed with the old file, so it can never replay onto the copy.
        """
        source = Path(source)
        check = cls._read_only(source)
        try:
            (result,) = check.execute("PRAGMA integrity_check").fetchone()
        finally:
            check.close()
        if result != "ok":
            raise StoreError(f"Backup {source} failed its integrity check")
        directory = Path(directory)
        lock = cls._take_lock(directory)
        copy = None
        try:
            with (
                source.open("rb") as reader,
                tempfile.NamedTemporaryFile(
                    dir=directory, prefix=".restore-", delete=False
                ) as writer,
            ):
                copy = Path(writer.name)
                shutil.copyfileobj(reader, writer)
                writer.flush()
                os.fsync(writer.fileno())
            target = cls.path(directory)
            for suffix in ("-wal", "-shm"):
                Path(f"{target}{suffix}").unlink(missing_ok=True)
            os.replace(copy, target)
            descriptor = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        except BaseException:
            if copy is not None:
                copy.unlink(missing_ok=True)
            raise
        finally:
            os.close(lock)

    @staticmethod
    def _read_only(path: Path) -> sqlite3.Connection:
        if not path.is_file():
            raise StoreError(f"No exchange store at {path}")
        connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
        except sqlite3.DatabaseError:
            version = None
        if version != SCHEMA_VERSION:
            connection.close()
            raise StoreError(
                f"{path} is not an exchange store of version {SCHEMA_VERSION}"
            )
        return connection

    @staticmethod
    def _take_lock(directory: Path) -> int:
        lock = os.open(directory / LOCK_FILENAME, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(lock)
            raise StoreError(
                f"Another exchange process is using {directory / FILENAME}"
            ) from None
        return lock

    @classmethod
    def memory(cls) -> Store:
        """An ephemeral store for tests and embedded use; nothing survives."""
        connection = sqlite3.connect(
            ":memory:", autocommit=True, check_same_thread=False
        )
        connection.executescript(_SCHEMA)
        return cls(connection)

    def close(self) -> None:
        self._db.close()
        if self._lock is not None:
            os.close(self._lock)
            self._lock = None

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield self._db
        except BaseException:
            # Autocommit connections end transactions only through SQL.
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            raise
        self._db.execute("COMMIT")

    # ---- Startup ----

    def adopt(
        self,
        instruments: Sequence[Instrument],
        accounts: Mapping[str, tuple[Mapping[str, Decimal], Funding]],
    ) -> Recovered:
        """Apply configuration to the store, or refuse without writing.

        An empty store records the instruments and every account. Later starts
        keep persisted balances, add new instruments and accounts, and refuse
        a removed or changed instrument or a changed funding policy for an
        existing account. An account's creation time is when this call first
        records it.
        """
        with self._transaction() as db:
            (stored,) = db.execute("SELECT instruments FROM state").fetchone()
            configured = {i.instrument_id: i for i in instruments}
            for persisted in _instruments(stored) if stored else ():
                current = configured.get(persisted.instrument_id)
                if current is None:
                    raise StoreConflict(
                        "Trading configuration conflicts with the exchange store: "
                        f"instrument {persisted.instrument_id} was removed"
                    )
                for field in fields(Instrument):
                    old, new = (
                        getattr(persisted, field.name),
                        getattr(current, field.name),
                    )
                    if old != new:
                        raise StoreConflict(
                            "Trading configuration conflicts with the exchange "
                            f"store: instrument {persisted.instrument_id} "
                            f"{field.name} changed from {old} to {new}"
                        )
            db.execute(
                "UPDATE state SET instruments = ?",
                (json.dumps([json.loads(_encode(i)) for i in instruments]),),
            )
            funding = dict(db.execute("SELECT account_id, funding FROM accounts"))
            for account, (_, policy) in sorted(accounts.items()):
                if account in funding and funding[account] != policy:
                    raise StoreConflict(
                        "Trading configuration conflicts with the exchange store: "
                        f"funding for account {account!r} changed from "
                        f"{funding[account]} to {policy}"
                    )
            created_at = datetime.now(UTC).isoformat()
            new = {a: v for a, v in accounts.items() if a not in funding}
            db.executemany(
                "INSERT INTO accounts (account_id, funding, created_at) "
                "VALUES (?, ?, ?)",
                [
                    (account, str(policy), created_at)
                    for account, (_, policy) in new.items()
                ],
            )
            db.executemany(
                "INSERT INTO balances VALUES (?, ?, ?)",
                [
                    (account, asset, format(amount, "f"))
                    for account, (balances, _) in new.items()
                    for asset, amount in balances.items()
                ],
            )
        return self._recover()

    def _recover(self) -> Recovered:
        db = self._db
        (commit_id,) = db.execute("SELECT commit_id FROM state").fetchone()
        balances: dict[str, dict[str, Decimal]] = {}
        for account, asset, amount in db.execute("SELECT * FROM balances"):
            balances.setdefault(account, {})[asset] = Decimal(amount)
        return Recovered(
            commit_id,
            {
                account: (
                    balances.get(account, {}),
                    Funding(funding),
                    datetime.fromisoformat(created),
                )
                for account, funding, created in db.execute(
                    "SELECT account_id, funding, created_at FROM accounts"
                )
            },
            tuple(
                _decode(OrderSnapshot, body)
                for (body,) in db.execute(
                    "SELECT body FROM orders WHERE terminal_at IS NULL "
                    "ORDER BY priority"
                )
            ),
            db.execute("SELECT coalesce(max(seq), 0) FROM trades").fetchone()[0],
            dict(
                db.execute(
                    "SELECT instrument_id, max(instrument_seq) FROM trades "
                    "GROUP BY instrument_id"
                )
            ),
            db.execute("SELECT coalesce(max(seq), 0) FROM news").fetchone()[0],
        )

    # ---- Durable writes ----

    def commit(
        self,
        *,
        commit_id: int,
        new_order_id: str | None,
        orders: Iterable[OrderSnapshot],
        fills: Mapping[str, Sequence[Fill]],
        trades: Sequence[tuple[int, Trade]],
        balances: Mapping[str, Mapping[str, Decimal]],
        at: float,
    ) -> None:
        """Make one command's complete changes durable, or none of them."""
        with self._transaction() as db:
            db.execute("UPDATE state SET commit_id = ?", (commit_id,))
            for order in orders:
                terminal_at = at if order.status in _TERMINAL else None
                filled = int(order.filled_quantity > 0)
                if order.order_id == new_order_id:
                    (seq,) = db.execute(
                        "UPDATE accounts SET order_count = order_count + 1 "
                        "WHERE account_id = ? RETURNING order_count",
                        (order.account_id,),
                    ).fetchone()
                    db.execute(
                        "INSERT INTO orders (order_id, account_id, account_seq, "
                        "priority, client_order_id, filled, terminal_at, body) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            order.order_id,
                            order.account_id,
                            seq,
                            commit_id,
                            order.client_order_id,
                            filled,
                            terminal_at,
                            _encode(order),
                        ),
                    )
                elif (
                    db.execute(
                        "UPDATE orders SET filled = ?, terminal_at = ?, body = ? "
                        "WHERE order_id = ?",
                        (filled, terminal_at, _encode(order), order.order_id),
                    ).rowcount
                    != 1
                ):
                    raise StoreError("a changed order is missing from the store")
            for account, owned in fills.items():
                (count,) = db.execute(
                    "UPDATE accounts SET fill_count = fill_count + ? "
                    "WHERE account_id = ? RETURNING fill_count",
                    (len(owned), account),
                ).fetchone()
                start = count - len(owned)
                db.executemany(
                    "INSERT INTO fills VALUES (?, ?, ?)",
                    [
                        (account, start + offset, _encode(fill))
                        for offset, fill in enumerate(owned, 1)
                    ],
                )
            db.executemany(
                "INSERT INTO trades VALUES (?, ?, ?, ?)",
                [
                    (int(trade.trade_id), trade.instrument_id, seq, _encode(trade))
                    for seq, trade in trades
                ],
            )
            db.executemany(
                "INSERT INTO balances VALUES (?, ?, ?) "
                "ON CONFLICT (account_id, asset) DO UPDATE SET amount = excluded.amount",
                [
                    (account, asset, format(amount, "f"))
                    for account, assets in balances.items()
                    for asset, amount in assets.items()
                ],
            )

    def prune(self, *, before: float, limit: int) -> int:
        """Delete up to limit zero-fill terminal orders finished before a time."""
        with self._transaction() as db:
            return db.execute(
                "DELETE FROM orders WHERE order_id IN (SELECT order_id FROM orders "
                "WHERE terminal_at IS NOT NULL AND filled = 0 AND terminal_at < ? "
                "LIMIT ?)",
                (before, limit),
            ).rowcount

    def append_news(self, seq: int, item: NewsItem) -> None:
        with self._transaction() as db:
            db.execute("INSERT INTO news VALUES (?, ?)", (seq, _encode(item)))

    # ---- History queries: each is a key lookup or an index range ----

    def order(self, order_id: str) -> OrderSnapshot | None:
        row = self._db.execute(
            "SELECT body FROM orders WHERE order_id = ?", (order_id,)
        ).fetchone()
        return row and _decode(OrderSnapshot, row[0])

    def client_order(self, account: str, client_order_id: str) -> OrderSnapshot | None:
        row = self._db.execute(
            "SELECT body FROM orders WHERE account_id = ? AND client_order_id = ?",
            (account, client_order_id),
        ).fetchone()
        return row and _decode(OrderSnapshot, row[0])

    def account_orders(self, account: str) -> tuple[OrderSnapshot, ...]:
        return tuple(
            _decode(OrderSnapshot, body)
            for (body,) in self._db.execute(
                "SELECT body FROM orders WHERE account_id = ? ORDER BY account_seq",
                (account,),
            )
        )

    def counts(self, account: str) -> tuple[int, int]:
        """Return the account's order and fill ordinals (their high watermarks)."""
        return self._db.execute(
            "SELECT order_count, fill_count FROM accounts WHERE account_id = ?",
            (account,),
        ).fetchone()

    def fill_counts(self) -> dict[str, int]:
        """Every account's number of fills; one row per account, not history."""
        return dict(self._db.execute("SELECT account_id, fill_count FROM accounts"))

    def orders_between(
        self, account: str, start: int, stop: int
    ) -> tuple[OrderSnapshot, ...]:
        """Orders with start < ordinal <= stop; pruned ordinals leave gaps."""
        return self._range(
            OrderSnapshot,
            "SELECT body FROM orders WHERE account_id = ? "
            "AND account_seq > ? AND account_seq <= ? ORDER BY account_seq",
            (account, start, stop),
        )

    def fills_between(self, account: str, start: int, stop: int) -> tuple[Fill, ...]:
        return self._range(
            Fill,
            "SELECT body FROM fills WHERE account_id = ? "
            "AND account_seq > ? AND account_seq <= ? ORDER BY account_seq",
            (account, start, stop),
        )

    def trades_between(
        self, instrument_id: str, start: int, stop: int
    ) -> tuple[Trade, ...]:
        """One instrument's trades with start < ordinal <= stop."""
        return self._range(
            Trade,
            "SELECT body FROM trades WHERE instrument_id = ? "
            "AND instrument_seq > ? AND instrument_seq <= ? ORDER BY instrument_seq",
            (instrument_id, start, stop),
        )

    def latest_trade(self, instrument_id: str) -> Trade | None:
        row = self._db.execute(
            "SELECT body FROM trades WHERE instrument_id = ? "
            "ORDER BY instrument_seq DESC LIMIT 1",
            (instrument_id,),
        ).fetchone()
        return None if row is None else _decode(Trade, row[0])

    def trades_since(self, instrument_id: str, moment: datetime) -> tuple[Trade, ...]:
        """One instrument's trades executed at or after moment, oldest first.

        Trade order follows execution time, so a binary search over point
        reads finds the first one without scanning or a time index.
        """
        (high,) = self._db.execute(
            "SELECT coalesce(max(instrument_seq), 0) FROM trades "
            "WHERE instrument_id = ?",
            (instrument_id,),
        ).fetchone()
        low = 1
        first = high + 1
        while low <= high:
            middle = (low + high) // 2
            row = self._db.execute(
                "SELECT instrument_seq, body FROM trades WHERE instrument_id = ? "
                "AND instrument_seq >= ? ORDER BY instrument_seq LIMIT 1",
                (instrument_id, middle),
            ).fetchone()
            if row is None:
                high = middle - 1
            elif _decode(Trade, row[1]).executed_at >= moment:
                first = min(first, row[0])
                high = middle - 1
            else:
                low = row[0] + 1
        return self._range(
            Trade,
            "SELECT body FROM trades WHERE instrument_id = ? "
            "AND instrument_seq >= ? ORDER BY instrument_seq",
            (instrument_id, first),
        )

    def news_between(self, start: int, stop: int) -> tuple[NewsItem, ...]:
        return self._range(
            NewsItem,
            "SELECT body FROM news WHERE seq > ? AND seq <= ? ORDER BY seq",
            (start, stop),
        )

    def _range[T](self, kind: type[T], query: str, parameters: tuple) -> tuple[T, ...]:
        return tuple(
            _decode(kind, body) for (body,) in self._db.execute(query, parameters)
        )
