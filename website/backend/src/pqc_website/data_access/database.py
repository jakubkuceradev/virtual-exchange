"""The website backend's SQLite file and the plumbing all stores share.

Stores hold only their SQL and turn rows into records. This module owns the
rest: the connection, the single-writer lock, transactions, schema versions,
upgrades and backups. Times are stored as integer microseconds since the Unix
epoch (`micros` and `moment` convert), so they sort and compare exactly.
"""

import fcntl
import os
import sqlite3
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from pqc_website.data_access.schema import MIGRATIONS, SCHEMA, SCHEMA_VERSION

FILENAME = "website.sqlite3"
LOCK_FILENAME = "website.lock"
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MICROSECOND = timedelta(microseconds=1)


class DatabaseError(RuntimeError):
    """The database is missing, locked, incompatible, or failed."""


def micros(moment: datetime) -> int:
    return (moment - _EPOCH) // _MICROSECOND


def moment(value: int) -> datetime:
    return _EPOCH + value * _MICROSECOND


class Statements:
    """Run SQL on one connection: the calls stores use for their queries."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def fetch_one(self, sql: str, params: Sequence = ()) -> tuple | None:
        return self._connection.execute(sql, params).fetchone()

    def fetch_all(self, sql: str, params: Sequence = ()) -> list[tuple]:
        return self._connection.execute(sql, params).fetchall()

    def execute(self, sql: str, params: Sequence = ()) -> int:
        """Run one statement; return how many rows it changed."""
        return self._connection.execute(sql, params).rowcount

    def execute_many(self, sql: str, rows: Iterable[Sequence]) -> None:
        self._connection.executemany(sql, rows)

    def insert(self, sql: str, params: Sequence = ()) -> int:
        """Run one INSERT; return the new row's id."""
        return self._connection.execute(sql, params).lastrowid


class Transaction(Statements):
    """Statements inside `Database.transaction()`: all commit, or none do."""


class Database(Statements):
    """Own website.sqlite3; one backend process holds it at a time.

    Statements called on the database directly commit one by one; group
    statements that must commit together in `transaction()`.
    """

    def __init__(self, connection: sqlite3.Connection, lock: int | None = None):
        super().__init__(connection)
        self._lock = lock

    @staticmethod
    def path(directory: str | Path) -> Path:
        return Path(directory) / FILENAME

    # ---- Lifecycle ----

    @classmethod
    def create(cls, directory: str | Path) -> Path:
        """Initialise an empty database; an operator action, never automatic."""
        path = cls.path(directory)
        try:
            path.open("xb").close()
        except FileExistsError:
            raise DatabaseError(f"A website store already exists at {path}") from None
        except OSError as error:
            raise DatabaseError(f"Cannot create the website store: {error}") from None
        connection = sqlite3.connect(path, autocommit=True)
        try:
            connection.execute("PRAGMA journal_mode = WAL")
            _run_script(connection, SCHEMA, SCHEMA_VERSION)
        finally:
            connection.close()
        return path

    @classmethod
    def open(cls, directory: str | Path) -> Database:
        """Open an initialised database and take the single-writer lock."""
        path = _existing(directory)
        lock = _take_lock(directory)
        try:
            connection = _connect(path)
            version = _version(connection)
            if version != SCHEMA_VERSION:
                connection.close()
                raise DatabaseError(_version_problem(path, version))
        except BaseException:
            os.close(lock)
            raise
        return cls(connection, lock)

    @classmethod
    def memory(cls) -> Database:
        """An ephemeral database for tests; nothing survives."""
        connection = sqlite3.connect(
            ":memory:", autocommit=True, check_same_thread=False
        )
        _run_script(connection, SCHEMA, SCHEMA_VERSION)
        return cls(connection)

    def close(self) -> None:
        self._connection.close()
        if self._lock is not None:
            os.close(self._lock)
            self._lock = None

    # ---- Transactions ----

    @contextmanager
    def transaction(self) -> Iterator[Transaction]:
        """Commit everything run on the yielded transaction, or roll it back."""
        self._connection.execute("BEGIN IMMEDIATE")
        try:
            yield Transaction(self._connection)
        except BaseException:
            if self._connection.in_transaction:
                self._connection.execute("ROLLBACK")
            raise
        self._connection.execute("COMMIT")

    # ---- Operator commands ----

    @classmethod
    def migrate(cls, directory: str | Path) -> tuple[int, int]:
        """Upgrade an older database to this version; return (from, to).

        Takes the single-writer lock, so the backend must be stopped. Each
        step commits on its own, so an interrupted upgrade resumes where it
        stopped.
        """
        path = _existing(directory)
        lock = _take_lock(directory)
        try:
            connection = _connect(path)
            try:
                before = _version(connection)
                if before > SCHEMA_VERSION:
                    raise DatabaseError(_version_problem(path, before))
                for version in range(before, SCHEMA_VERSION):
                    if version not in MIGRATIONS:
                        raise DatabaseError(
                            f"No upgrade from schema version {version} at {path}"
                        )
                    _run_script(connection, MIGRATIONS[version], version + 1)
            finally:
                connection.close()
        finally:
            os.close(lock)
        return before, SCHEMA_VERSION

    @classmethod
    def backup(cls, directory: str | Path, destination: str | Path) -> None:
        """Copy one consistent committed state while the backend keeps running.

        Reads through a separate read-only connection, so it needs no lock.
        """
        path, destination = _existing(directory), Path(destination)
        if destination.exists():
            raise DatabaseError(f"{destination} already exists")
        connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            connection.execute("PRAGMA busy_timeout = 5000")
            connection.execute("VACUUM INTO ?", (str(destination),))
        finally:
            connection.close()


def _existing(directory: str | Path) -> Path:
    path = Database.path(directory)
    if not path.is_file():
        raise DatabaseError(
            f"No website store at {path}; initialise one with "
            "`python -m pqc_website.admin init-store`"
        )
    return path


def _take_lock(directory: str | Path) -> int:
    lock = os.open(Path(directory) / LOCK_FILENAME, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(lock)
        raise DatabaseError(
            f"Another website backend is using {Database.path(directory)}"
        ) from None
    return lock


def _connect(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(
        f"{path.resolve().as_uri()}?mode=rw",
        uri=True,
        autocommit=True,
        check_same_thread=False,
    )
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute("PRAGMA synchronous = FULL")
    connection.execute("PRAGMA busy_timeout = 5000")
    return connection


def _version(connection: sqlite3.Connection) -> int:
    return connection.execute("PRAGMA user_version").fetchone()[0]


def _version_problem(path: Path, version: int) -> str:
    if version < SCHEMA_VERSION:
        return (
            f"The website store at {path} has schema version {version}; upgrade "
            "it with `python -m pqc_website.admin migrate-store`"
        )
    return (
        f"The website store at {path} has schema version {version}; "
        f"this backend needs version {SCHEMA_VERSION}"
    )


def _run_script(connection: sqlite3.Connection, sql: str, version: int) -> None:
    """Run `sql` and set the schema version in one transaction."""
    try:
        connection.executescript(
            f"BEGIN IMMEDIATE;\n{sql}\nPRAGMA user_version = {version};\nCOMMIT;"
        )
    except BaseException:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
