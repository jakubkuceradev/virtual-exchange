"""Durable competition observations.

The backend writes each sampling tick in one transaction: mark samples,
new baselines, frozen standings, series points and the latest observation.
Amounts are stored as decimal strings.
"""

import json
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from pqc_website.data_access.database import Database, micros, moment


@dataclass(frozen=True, slots=True)
class Baseline:
    value: Decimal
    fill_count: int
    at: datetime


@dataclass(frozen=True, slots=True)
class Frozen:
    """Final standings of a finished period; rows are (rank, account, return)."""

    period: str
    start: datetime
    end: datetime
    frozen_at: datetime
    rows: tuple[tuple[int, str, Decimal], ...]


@dataclass(slots=True)
class Tick:
    """Everything one sampling tick writes."""

    state: dict
    #: (instrument ID, time, price) price samples; None when it had no price.
    marks: list[tuple[str, datetime, Decimal | None]]
    prune_marks_before: datetime
    baselines: list[tuple[str, datetime | None, str, Baseline]] = field(
        default_factory=list
    )
    frozen: list[Frozen] = field(default_factory=list)
    series: list[tuple[str, datetime, Decimal]] = field(default_factory=list)
    prune_series_before: datetime | None = None


class CompetitionDataStore:
    """Read and write the competition tables of the website database."""

    def __init__(self, database: Database) -> None:
        self._db = database

    # ---- Startup ----

    def state(self) -> dict:
        (body,) = self._db.fetch_one("SELECT body FROM state")
        return json.loads(body)

    def marks(self) -> dict[str, tuple[tuple[datetime, Decimal | None], ...]]:
        """Each instrument's recent price samples, oldest first."""
        samples: dict[str, list[tuple[datetime, Decimal | None]]] = {}
        rows = self._db.fetch_all(
            "SELECT instrument_id, at, price FROM marks ORDER BY instrument_id, at"
        )
        for instrument_id, at, price in rows:
            samples.setdefault(instrument_id, []).append(
                (moment(at), None if price is None else Decimal(price))
            )
        return {instrument_id: tuple(rows) for instrument_id, rows in samples.items()}

    def baselines(self, period: str, start: datetime | None) -> dict[str, Baseline]:
        rows = self._db.fetch_all(
            "SELECT account_id, value, fill_count, at FROM baselines "
            "WHERE period = ? AND start = ?",
            (period, _start(start)),
        )
        return {
            account: Baseline(Decimal(value), fills, moment(at))
            for account, value, fills, at in rows
        }

    # ---- Durable writes ----

    def write(self, tick: Tick) -> None:
        with self._db.transaction() as tx:
            tx.execute("UPDATE state SET body = ?", (json.dumps(tick.state),))

            tx.execute_many(
                "INSERT INTO marks VALUES (?, ?, ?)",
                [
                    (instrument_id, micros(at), None if price is None else str(price))
                    for instrument_id, at, price in tick.marks
                ],
            )
            tx.execute(
                "DELETE FROM marks WHERE at < ?", (micros(tick.prune_marks_before),)
            )

            tx.execute_many(
                "INSERT INTO baselines VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (
                        period,
                        _start(start),
                        account,
                        str(b.value),
                        b.fill_count,
                        micros(b.at),
                    )
                    for period, start, account, b in tick.baselines
                ],
            )

            tx.execute_many(
                "INSERT INTO frozen VALUES (?, ?, ?, ?, ?)",
                [
                    (
                        f.period,
                        micros(f.start),
                        micros(f.end),
                        micros(f.frozen_at),
                        json.dumps(
                            [[rank, account, str(ret)] for rank, account, ret in f.rows]
                        ),
                    )
                    for f in tick.frozen
                ],
            )

            tx.execute_many(
                "INSERT INTO series VALUES (?, ?, ?)",
                [(a, micros(at), str(v)) for a, at, v in tick.series],
            )
            if tick.prune_series_before is not None:
                tx.execute(
                    "DELETE FROM series WHERE at < ?",
                    (micros(tick.prune_series_before),),
                )

    # ---- Reads ----

    def frozen_list(self, period: str) -> tuple[Frozen, ...]:
        rows = self._db.fetch_all(
            "SELECT period, start, end, frozen_at, rows FROM frozen "
            "WHERE period = ? ORDER BY start DESC",
            (period,),
        )
        return tuple(_frozen(row) for row in rows)

    def frozen(self, period: str, start: datetime) -> Frozen | None:
        row = self._db.fetch_one(
            "SELECT period, start, end, frozen_at, rows FROM frozen "
            "WHERE period = ? AND start = ?",
            (period, micros(start)),
        )
        return None if row is None else _frozen(row)

    def series(self, account: str, since: datetime) -> tuple[tuple[datetime, Decimal]]:
        rows = self._db.fetch_all(
            "SELECT at, value FROM series WHERE account_id = ? AND at >= ? ORDER BY at",
            (account, micros(since)),
        )
        return tuple((moment(at), Decimal(value)) for at, value in rows)


def _start(start: datetime | None) -> int:
    """The continuous period has no start; it is stored as 0."""
    return 0 if start is None else micros(start)


def _frozen(row: tuple) -> Frozen:
    period, start, end, frozen_at, rows = row
    return Frozen(
        period,
        moment(start),
        moment(end),
        moment(frozen_at),
        tuple((rank, account, Decimal(ret)) for rank, account, ret in json.loads(rows)),
    )
