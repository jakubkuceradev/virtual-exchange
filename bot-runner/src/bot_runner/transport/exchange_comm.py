"""The exchange REST API, with errors split by whether the outcome is known."""

import asyncio
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import httpx2

from bot_runner.strategy.actions import Place
from bot_runner.strategy.types import Instrument, Order


class ExchangeRejected(Exception):
    """The exchange answered and refused; ``code`` is its stable error code."""

    def __init__(self, status: int, code: str) -> None:
        super().__init__(f"HTTP {status}: {code}")
        self.status = status
        self.code = code


class ExchangeUnavailable(Exception):
    """No usable answer (network, timeout, 5xx): a command may or may not have
    taken effect."""


@dataclass(frozen=True, slots=True)
class AccountSnapshot:
    process_id: str
    commit_id: int
    totals: dict[str, Decimal]  # asset -> available + reserved
    orders: tuple[Order, ...]  # retained orders, open and finished


def amount(value: Decimal) -> str:
    """The exchange's canonical decimal string: plain notation, no sign."""
    return format(value, "f")


class RateLimiter:
    """Space requests evenly; the exchange itself has no request limits yet."""

    def __init__(self, per_second: float | None) -> None:
        self._interval = 1 / per_second if per_second else 0.0
        self._next = 0.0

    async def wait(self) -> None:
        if not self._interval:
            return
        now = asyncio.get_running_loop().time()
        if now < self._next:
            await asyncio.sleep(self._next - now)
        self._next = max(now, self._next) + self._interval


class ExchangeComm:
    def __init__(self, client: httpx2.AsyncClient, limiter: RateLimiter) -> None:
        self._client = client
        self._limiter = limiter

    async def _request(self, method: str, path: str, **kwargs) -> Any:
        await self._limiter.wait()
        try:
            response = await self._client.request(method, path, **kwargs)
        except httpx2.HTTPError as error:
            raise ExchangeUnavailable(f"{method} {path}: {error!r}") from None
        if response.status_code >= 500:
            raise ExchangeUnavailable(f"{method} {path}: HTTP {response.status_code}")
        try:
            body = response.json()
        except ValueError:
            raise ExchangeUnavailable(
                f"{method} {path}: response is not JSON"
            ) from None
        if response.status_code >= 400:
            code = body.get("error") if isinstance(body, dict) else None
            raise ExchangeRejected(response.status_code, code or "unknown_error")
        return body

    async def identity(self) -> str:
        return (await self._request("GET", "/identity"))["account_id"]

    async def instruments(self) -> tuple[Instrument, ...]:
        body = await self._request("GET", "/instruments")
        return tuple(Instrument.from_wire(raw) for raw in body["data"])

    async def account_snapshot(self, instrument_id: str) -> AccountSnapshot:
        """Balances of every asset, and the account's orders on one instrument."""
        body = await self._request("GET", "/account/snapshot")
        return AccountSnapshot(
            body["process_id"],
            int(body["commit_id"]),
            {
                raw["asset_id"]: Decimal(raw["available"]) + Decimal(raw["reserved"])
                for raw in body["balances"]
            },
            tuple(
                Order.from_wire(raw)
                for raw in body["orders"]
                if raw["instrument_id"] == instrument_id
            ),
        )

    async def place(self, instrument_id: str, order: Place) -> str:
        """Submit; returns the exchange order ID. Fills arrive on the stream."""
        body = await self._request(
            "POST",
            "/orders",
            json={
                "instrument_id": instrument_id,
                "side": order.side.value,
                "price": amount(order.price),
                "quantity": amount(order.quantity),
                "time_in_force": order.time_in_force.value,
                "client_order_id": order.client_order_id,
            },
        )
        return body["order_id"]

    async def cancel(self, order_id: str) -> None:
        await self._request("DELETE", f"/orders/{order_id}")

    async def order_by_client(self, client_order_id: str) -> Order | None:
        """Look up a submission by client ID; None if the exchange has none."""
        try:
            body = await self._request("GET", f"/orders/client:{client_order_id}")
        except ExchangeRejected as error:
            if error.code == "order_not_found":
                return None
            raise
        return Order.from_wire(body["data"])
