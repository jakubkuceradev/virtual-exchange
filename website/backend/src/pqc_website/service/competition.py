"""Valuation, baselines, eligibility, rankings and history for the competition.

`Competition.observe` takes one sample of exchange facts (every account's
totals per asset and fill count, and each instrument's price) and is the only
writer. An account is valued in the instruments' common quote currency: each
asset it holds at the time-weighted mark of the instrument trading it.
Everything it derives is persisted in one store transaction before memory
changes, so a failed write leaves the previous state intact for the next tick.
"""

import logging
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal, localcontext

from pqc_website.data_access.competition_store import (
    Baseline,
    CompetitionDataStore,
    Frozen,
    Tick,
)
from pqc_website.data_access.database import micros, moment
from pqc_website.exchange_client import AccountRow, Market
from pqc_website.service import periods
from pqc_website.service.marks import PRECISION, WINDOW, MarkWindow
from pqc_website.service.periods import CALENDAR, Period

_log = logging.getLogger(__name__)

TOLERANCE = timedelta(seconds=30)  # an observation this close counts as "at"
SERIES_INTERVAL = timedelta(minutes=10)
SERIES_RETENTION = timedelta(days=365)

NOT_FUNDED = "not_funded"
NO_FILLS = "no_fills"
NO_VALUATION = "no_valuation"


@dataclass(frozen=True, slots=True)
class Position:
    """A caller's place in one period; rank is None when unranked."""

    ret: Decimal | None
    rank: int | None
    reason: str | None
    baseline: Decimal | None  # the account's value at its period baseline


@dataclass(frozen=True, slots=True)
class Standings:
    period: Period
    start: datetime | None
    end: datetime | None
    rows: tuple[tuple[int, str, Decimal], ...]  # rank, account, return
    positions: dict[str, Position]


@dataclass(frozen=True, slots=True)
class Snapshot:
    computed_at: datetime
    #: Each instrument's mark; None while it has no price.
    marks: dict[str, Decimal | None]
    values: dict[str, Decimal | None]
    funded: dict[str, bool]
    standings: dict[Period, Standings]


@dataclass(frozen=True, slots=True)
class _Observation:
    at: datetime
    rows: dict[str, AccountRow]


def rank(entries: Iterable[tuple[str, Decimal]]) -> tuple[tuple[int, str, Decimal]]:
    """Order by return, highest first; equal returns share a rank (1, 2, 2, 4)."""
    ordered = sorted(entries, key=lambda entry: (-entry[1], entry[0]))
    result, previous, current = [], None, 0
    for index, (account, ret) in enumerate(ordered, start=1):
        if ret != previous:
            current, previous = index, ret
        result.append((current, account, ret))
    return tuple(result)


#: Each asset's price in the valuation currency (the currency itself is 1).
type Prices = Mapping[str, Decimal]


def _value(row: AccountRow, prices: Prices) -> Decimal | None:
    """Every asset held at its price; None while a held asset has no price."""
    value = Decimal(0)
    with localcontext(prec=PRECISION):
        for asset, amount in row.totals.items():
            if amount == 0:
                continue
            price = prices.get(asset)
            if price is None:
                return None
            value += amount * price
    return value


def _currency(markets: Sequence[Market]) -> str:
    currencies = {market.quote_asset for market in markets}
    if len(currencies) != 1:
        raise ValueError(
            "instruments must share one quote currency to be valued; "
            f"found {sorted(currencies)}"
        )
    return currencies.pop()


def _return(value: Decimal | None, baseline: Baseline | None) -> Decimal | None:
    if value is None or baseline is None or baseline.value <= 0:
        return None
    with localcontext(prec=PRECISION):
        return value / baseline.value - 1


class Competition:
    """Own the competition state; persist through `store` before applying."""

    def __init__(self, store: CompetitionDataStore) -> None:
        self._store = store
        state = store.state()
        self._marks = {
            instrument_id: MarkWindow(samples)
            for instrument_id, samples in store.marks().items()
        }
        self._starts: dict[Period, datetime] = {
            Period(kind): moment(at) for kind, at in state.get("starts", {}).items()
        }
        self._last: _Observation | None = None
        if "last" in state:
            self._last = _Observation(
                moment(state["last"]["at"]),
                {row[0]: _row(row) for row in state["last"]["rows"]},
            )
        self._series_slot: int | None = state.get("series_slot")
        self._baselines: dict[tuple[Period, datetime | None], dict[str, Baseline]] = {
            (Period.CONTINUOUS, None): store.baselines(Period.CONTINUOUS, None)
        }
        for kind, start in self._starts.items():
            self._baselines[(kind, start)] = store.baselines(kind, start)
        self.snapshot: Snapshot | None = None

    @property
    def store(self) -> CompetitionDataStore:
        return self._store

    def observe(
        self,
        now: datetime,
        accounts: Iterable[AccountRow],
        markets: Sequence[Market],
        prices: Mapping[str, Decimal | None],
    ) -> Snapshot:
        """Record one sample; derive baselines, standings, freezes and series.

        prices gives each market's current price (None without one).
        """
        if self._last is not None and now <= self._last.at:
            raise ValueError("observations must advance in time")
        currency = _currency(markets)
        rows = {row.account_id: row for row in accounts}
        current = _Observation(now, rows)
        marks = {}
        for market in markets:
            window = MarkWindow(
                self._marks.get(market.instrument_id, MarkWindow()).samples
            )
            window.add(now, prices.get(market.instrument_id))
            # Keep what averages from one window ago need: boundary marks.
            window.prune(now - WINDOW)
            marks[market.instrument_id] = window

        def prices_at(moment: datetime) -> dict[str, Decimal]:
            result = {currency: Decimal(1)}
            for market in markets:
                mark = marks[market.instrument_id].mark(moment)
                if mark is not None:
                    result[market.base_asset] = mark
            return result

        current_prices = prices_at(now)
        starts = dict(self._starts)
        baselines = {key: dict(value) for key, value in self._baselines.items()}
        tick = Tick(
            {},
            [(i, now, prices.get(i)) for i in marks],
            min(window.samples[0][0] for window in marks.values()),
        )

        for kind in CALENDAR:
            start = periods.start(kind, now)
            previous = starts.get(kind)
            if previous == start:
                continue
            baselines.setdefault((kind, start), {})
            starts[kind] = start
            if previous is None:
                continue  # first run: baselines come from the catch-up below
            at, observation = self._boundary(start, current)
            boundary_prices = prices_at(at)
            frozen_rows = self._standings(
                kind,
                previous,
                observation.rows,
                boundary_prices,
                baselines.pop((kind, previous), {}),
            ).rows
            tick.frozen.append(
                Frozen(kind, previous, periods.end(kind, previous), at, frozen_rows)
            )
            for account, row in observation.rows.items():
                if row.created_at >= start:
                    continue
                value = _value(row, boundary_prices)
                if value is None:
                    _log.warning(
                        "no valuation for %s at the %s boundary %s",
                        account,
                        kind,
                        start,
                    )
                    continue  # caught up below once it can be valued
                baseline = Baseline(value, row.fill_count, at)
                baselines[(kind, start)][account] = baseline
                tick.baselines.append((kind, start, account, baseline))

        # Catch up baselines: late joiners, first runs and deferred boundaries.
        values = {account: _value(row, current_prices) for account, row in rows.items()}
        for (kind, start), known in baselines.items():
            for account, row in rows.items():
                if account in known or values[account] is None:
                    continue
                joined = start is None or row.created_at >= start
                if joined and now - row.created_at > TOLERANCE:
                    _log.warning(
                        "%s baseline for %s set at first observation %s, "
                        "after creation %s",
                        kind,
                        account,
                        now,
                        row.created_at,
                    )
                elif not joined:
                    _log.warning(
                        "%s baseline for %s set at %s, after the period start %s",
                        kind,
                        account,
                        now,
                        start,
                    )
                baseline = Baseline(
                    values[account], 0 if joined else row.fill_count, now
                )
                known[account] = baseline
                tick.baselines.append((kind, start, account, baseline))

        slot = micros(now) // (SERIES_INTERVAL // timedelta(microseconds=1))
        valued = [(a, now, v) for a, v in values.items() if v is not None]
        if valued and slot != self._series_slot:
            tick.series = valued
            tick.prune_series_before = now - SERIES_RETENTION
            series_slot = slot
        else:
            series_slot = self._series_slot

        snapshot = Snapshot(
            now,
            {i: window.mark(now) for i, window in marks.items()},
            values,
            {account: row.funded for account, row in rows.items()},
            {
                kind: self._standings(
                    kind, start, rows, current_prices, baselines[(kind, start)]
                )
                for kind, start in [(Period.CONTINUOUS, None), *starts.items()]
            },
        )
        tick.state = {
            "starts": {kind: micros(start) for kind, start in starts.items()},
            "series_slot": series_slot,
            "last": {"at": micros(now), "rows": [_wire(row) for row in rows.values()]},
        }
        self._store.write(tick)

        self._marks = marks
        self._starts = starts
        self._baselines = baselines
        self._last = current
        self._series_slot = series_slot
        self.snapshot = snapshot
        return snapshot

    def _boundary(
        self, boundary: datetime, current: _Observation
    ) -> tuple[datetime, _Observation]:
        """Choose the moment and observation that value accounts at a boundary."""
        last = self._last
        if last is not None and boundary - TOLERANCE <= last.at <= boundary:
            return boundary, last
        _log.warning(
            "not observing at the boundary %s; using the observation at %s",
            boundary,
            current.at,
        )
        return current.at, current

    @staticmethod
    def _standings(
        kind: Period,
        start: datetime | None,
        rows: dict[str, AccountRow],
        prices: Prices,
        baselines: dict[str, Baseline],
    ) -> Standings:
        positions: dict[str, Position] = {}
        eligible: list[tuple[str, Decimal]] = []
        for account, row in rows.items():
            baseline = baselines.get(account)
            ret = _return(_value(row, prices), baseline)
            if not row.funded:
                reason = NOT_FUNDED
            elif ret is None:
                reason = NO_VALUATION
            elif row.fill_count <= baseline.fill_count:
                reason = NO_FILLS
            else:
                reason = None
                eligible.append((account, ret))
            value = None if baseline is None else baseline.value
            positions[account] = Position(ret, None, reason, value)
        ranked = rank(eligible)
        for position, account, _ in ranked:
            positions[account] = replace(positions[account], rank=position, reason=None)
        end = periods.end(kind, start) if start is not None else None
        return Standings(kind, start, end, ranked, positions)

    # ---- Reads ----

    def series(self, account: str) -> tuple[tuple[datetime, Decimal], ...]:
        if self.snapshot is None:
            return ()
        since = self.snapshot.computed_at - SERIES_RETENTION
        return self._store.series(account, since)


def _wire(row: AccountRow) -> list:
    return [
        row.account_id,
        row.funded,
        micros(row.created_at),
        {asset: str(total) for asset, total in row.totals.items()},
        row.fill_count,
    ]


def _row(wire: list) -> AccountRow:
    account, funded, created, totals, fills = wire
    return AccountRow(
        account,
        funded,
        moment(created),
        {asset: Decimal(total) for asset, total in totals.items()},
        fills,
    )
