"""The backend's only view of the exchange: its published HTTP API."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

import httpx2


class ExchangeUnavailable(RuntimeError):
    """The exchange did not answer, or answered with an unexpected response."""


class IdentityRejected(Exception):
    """The exchange rejected the caller's credentials; carries its status."""

    def __init__(self, status: int, body: dict) -> None:
        super().__init__(status)
        self.status = status
        self.body = body


@dataclass(frozen=True, slots=True)
class AccountRow:
    """One account in an exchange `/accounts` listing."""

    account_id: str
    funded: bool
    created_at: datetime
    #: Every asset's total, reserved amounts included.
    totals: dict[str, Decimal]
    fill_count: int


@dataclass(frozen=True, slots=True)
class Market:
    """One instrument the exchange lists: the asset it prices, and in what."""

    instrument_id: str
    base_asset: str
    quote_asset: str


class ExchangeClient:
    """Read published exchange facts over HTTP.

    The observer token needs only the exchange's `observe_accounts` grant.
    """

    def __init__(self, client: httpx2.AsyncClient, observer_token: str) -> None:
        self._client = client
        self._observer = {"Authorization": "Bearer " + observer_token}

    async def _get(self, path: str, **kwargs) -> httpx2.Response:
        try:
            return await self._client.get(path, **kwargs)
        except httpx2.HTTPError as error:
            raise ExchangeUnavailable(f"GET {path}: {error}") from None

    async def _json(self, path: str, **kwargs) -> dict:
        response = await self._get(path, **kwargs)
        if response.status_code != 200:
            raise ExchangeUnavailable(f"GET {path}: HTTP {response.status_code}")
        return response.json()

    async def accounts(self) -> tuple[AccountRow, ...]:
        """Every account at one exchange commit."""
        body = await self._json("/accounts", headers=self._observer)
        try:
            return tuple(
                AccountRow(
                    row["account_id"],
                    row["funding"] == "funded",
                    datetime.fromisoformat(row["created_at"]),
                    {asset: Decimal(total) for asset, total in row["totals"].items()},
                    int(row["fill_count"]),
                )
                for row in body["data"]
            )
        except (KeyError, TypeError, ValueError, ArithmeticError) as error:
            raise ExchangeUnavailable(f"malformed /accounts: {error!r}") from None

    async def markets(self) -> tuple[Market, ...]:
        """Every instrument the exchange lists."""
        body = await self._json("/instruments")
        try:
            return tuple(
                Market(
                    str(item["instrument_id"]),
                    str(item["base_asset"]),
                    str(item["quote_asset"]),
                )
                for item in body["data"]
            )
        except (KeyError, TypeError) as error:
            raise ExchangeUnavailable(f"malformed /instruments: {error!r}") from None

    async def price(self, instrument_id: str) -> Decimal | None:
        """One instrument's book mid when two-sided, else its last trade price,
        else None."""
        params = {"instrument_id": instrument_id}
        book = (await self._json("/book", params=params))["data"]
        bids = [Decimal(level["price"]) for level in book["bids"]]
        asks = [Decimal(level["price"]) for level in book["asks"]]
        if bids and asks:
            return (max(bids) + min(asks)) / 2
        trades = await self._json("/trades", params={**params, "limit": 1})
        return Decimal(trades["data"][0]["price"]) if trades["data"] else None

    async def instrument_ids(self) -> frozenset[str]:
        """The IDs of every instrument the exchange lists."""
        body = await self._json("/instruments")
        try:
            return frozenset(str(item["instrument_id"]) for item in body["data"])
        except (KeyError, TypeError) as error:
            raise ExchangeUnavailable(f"malformed /instruments: {error!r}") from None

    async def identity(self, authorization: str) -> str:
        """Resolve a caller's Authorization header to their exchange account."""
        response = await self._get(
            "/identity", headers={"Authorization": authorization}
        )
        if response.status_code in (401, 403):
            raise IdentityRejected(response.status_code, response.json())
        if response.status_code != 200:
            raise ExchangeUnavailable(f"GET /identity: HTTP {response.status_code}")
        return response.json()["account_id"]
