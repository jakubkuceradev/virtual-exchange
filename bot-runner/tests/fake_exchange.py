"""A fake exchange for tests: a real WebSocket server and mocked REST."""

import asyncio
import json

import httpx2

INSTRUMENT = {
    "instrument_id": "ABC-USD",
    "base_asset": "ABC",
    "quote_asset": "USD",
    "price_increment": "0.01",
    "quantity_increment": "0.1",
}
#: The instrument's market channels; orders and fills are account-wide.
BOOK, TRADES = "book:ABC-USD", "trades:ABC-USD"


def frame(channel, kind, sequence, commit_id, payload, process_id="p1"):
    return json.dumps(
        {
            "process_id": process_id,
            "channel": channel,
            "type": kind,
            "sequence": sequence,
            "commit_id": commit_id,
            "part": 1,
            "parts": 1,
            "payload": payload,
        }
    )


def order(order_id, status="open", version=1, client=None, filled="0", remaining="1"):
    return {
        "order_id": order_id,
        "account_id": "bot",
        "instrument_id": "ABC-USD",
        "side": "buy",
        "quantity": "1",
        "filled_quantity": filled,
        "limit_price": "99.5",
        "status": status,
        "accepted_at": "2026-11-26T10:00:00+00:00",
        "remaining_quantity": remaining,
        "client_order_id": client,
        "cancelled_quantity": "0",
        "prevented_quantity": "0",
        "commit_version": version,
        "time_in_force": "GTC",
    }


def trade(price):
    return {
        "trade_id": "t1",
        "instrument_id": "ABC-USD",
        "price": price,
        "quantity": "1",
        "executed_at": "2026-11-26T10:00:01+00:00",
        "maker_order_id": "m",
        "taker_order_id": "t",
        "side": "sell",
    }


def respond(body, status=200):
    return httpx2.Response(status, json=body)


class FakeExchange:
    def __init__(self) -> None:
        self.baselines = {BOOK: 5, "fills": 0, "orders": 0, TRADES: 2}
        self.commit = 10
        self.orders: list[dict] = []  # what /account/snapshot reports
        self.posts: list[dict] = []
        self.deletes: list[str] = []
        self.accepted: dict[str, str] = {}  # client ID -> order ID
        self.fail_posts = 0
        self.lose_response = False
        self.reject_code: str | None = None
        self.close_with: int | None = None
        self.connections = 0
        self.outbox: asyncio.Queue | None = None

    def send(self, message: str) -> None:
        self.outbox.put_nowait(message)

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        path, method = request.url.path, request.method
        if path == "/identity":
            return respond({"account_id": "bot", "permissions": ["read", "trade"]})
        if path == "/instruments":
            return respond({"process_id": "p1", "data": [INSTRUMENT]})
        if path == "/account/snapshot":
            return respond(
                {
                    "process_id": "p1",
                    "commit_id": self.commit,
                    "balances": [
                        {"asset_id": "ABC", "available": "2", "reserved": "0"},
                        {"asset_id": "USD", "available": "900", "reserved": "100"},
                    ],
                    "orders": self.orders,
                    "fill_high_watermark": 0,
                    "channel_baselines": self.baselines,
                }
            )
        if path == "/orders" and method == "POST":
            body = json.loads(request.content)
            self.posts.append(body)
            if self.fail_posts:
                self.fail_posts -= 1
                raise httpx2.ConnectError("connection reset", request=request)
            if self.reject_code:
                return respond({"error": self.reject_code}, 409)
            order_id = f"o{len(self.accepted) + 1}"
            self.accepted[body["client_order_id"]] = order_id
            if self.lose_response:
                self.lose_response = False
                raise httpx2.ReadTimeout("lost", request=request)
            return respond(
                {
                    "order_id": order_id,
                    "client_order_id": body["client_order_id"],
                    "accepted_at": "2026-11-26T10:00:00+00:00",
                    "process_id": "p1",
                },
                201,
            )
        if path.startswith("/orders/client:"):
            client = path.removeprefix("/orders/client:")
            if client not in self.accepted:
                return respond({"error": "order_not_found"}, 404)
            found = order(self.accepted[client], client=client)
            return respond({"process_id": "p1", "data": found})
        if path.startswith("/orders/") and method == "DELETE":
            self.deletes.append(path.removeprefix("/orders/"))
            return respond({"order_id": "x", "process_id": "p1", "commit_id": 1})
        return respond({"error": "not_found"}, 404)

    async def ws(self, connection) -> None:
        self.connections += 1
        await connection.recv()  # the subscription
        if self.close_with:
            await connection.close(self.close_with, "invalid_token")
            return
        await connection.send(
            frame("control", "subscribed", 0, self.commit, {"channels": self.baselines})
        )
        book = {
            "bids": [{"price": "99", "quantity": "2"}],
            "asks": [{"price": "101", "quantity": "3"}],
        }
        for kind, payload in (
            ("snapshot_start", {}),
            ("snapshot", book),
            ("snapshot_end", {}),
        ):
            await connection.send(
                frame(BOOK, kind, self.baselines[BOOK], self.commit, payload)
            )
        self.outbox = outbox = asyncio.Queue()
        closed = asyncio.create_task(connection.wait_closed())
        while True:
            get = asyncio.create_task(outbox.get())
            done, _ = await asyncio.wait({get, closed}, return_when="FIRST_COMPLETED")
            if closed in done:
                get.cancel()
                return
            await connection.send(get.result())
