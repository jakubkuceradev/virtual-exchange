"""Load operator instruments and allocations independently of credentials.

The trading configuration (version 2) lists instruments and accounts::

    {"version": 2,
     "instruments": [{"instrument_id": "QC-EUR", "base_asset": "QC",
                      "quote_asset": "EUR", "price_increment": "0.01",
                      "quantity_increment": "0.1"}],
     "accounts": {"alice": {"balances": {"EUR": "1000", "QC": "10"}},
                  "mm-01": {"funding": "unlimited"}}}

Balances name assets of the listed instruments; an omitted balance is zero and
an omitted funding policy is funded.
"""

import json
from decimal import Decimal
from pathlib import Path

from virtual_exchange.types import Funding, Instrument

VERSION = 2
_INSTRUMENT_FIELDS = {
    "instrument_id",
    "base_asset",
    "quote_asset",
    "price_increment",
    "quantity_increment",
}


class TradingConfigurationError(ValueError):
    """Reject invalid configuration without including its contents."""


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _instrument(raw: object) -> Instrument:
    if (
        not isinstance(raw, dict)
        or set(raw) != _INSTRUMENT_FIELDS
        or any(not isinstance(v, str) for v in raw.values())
    ):
        raise ValueError
    return Instrument(
        **{
            **raw,
            "price_increment": Decimal(raw["price_increment"]),
            "quantity_increment": Decimal(raw["quantity_increment"]),
        }
    )


def load_config(
    path: str | Path,
) -> tuple[tuple[Instrument, ...], dict[str, dict[str, Decimal]], dict[str, Funding]]:
    """Return the instruments, each account's balances by asset, and funding."""
    try:
        config = json.loads(
            Path(path).read_text(encoding="utf-8"), object_pairs_hook=_unique
        )
        if (
            not isinstance(config, dict)
            or set(config) != {"version", "instruments", "accounts"}
            or type(config["version"]) is not int
            or config["version"] != VERSION
            or not isinstance(config["instruments"], list)
            or not config["instruments"]
            or not isinstance(config["accounts"], dict)
        ):
            raise ValueError
        instruments = tuple(_instrument(raw) for raw in config["instruments"])
        if len({i.instrument_id for i in instruments}) != len(instruments):
            raise ValueError
        assets = {i.base_asset for i in instruments} | {
            i.quote_asset for i in instruments
        }
        allocations = {}
        funding = {}
        for account, values in config["accounts"].items():
            if (
                not account
                or not isinstance(values, dict)
                or not set(values) <= {"balances", "funding"}
            ):
                raise ValueError
            balances = values.get("balances", {})
            if (
                not isinstance(balances, dict)
                or not set(balances) <= assets
                or any(not isinstance(v, str) for v in balances.values())
            ):
                raise ValueError
            allocations[account] = {a: Decimal(v) for a, v in balances.items()}
            # Unknown policies raise ValueError.
            funding[account] = Funding(values.get("funding", Funding.FUNDED))
        return instruments, allocations, funding
    except (
        OSError,
        UnicodeError,
        ValueError,
        TypeError,
        ArithmeticError,
        RecursionError,
    ):
        raise TradingConfigurationError("Invalid trading configuration") from None
