"""Verify funded REST operations, reconciliation, and permission boundaries."""

import hashlib
from decimal import Decimal
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from virtual_exchange.api import create_app
from virtual_exchange.auth import Authenticator
from virtual_exchange.exchange import Exchange
from virtual_exchange.types import AuthenticatedIdentity, Instrument, Permission


@pytest.fixture
def api():
    instrument = Instrument("ABC-USD", "ABC", "USD", Decimal("0.01"), Decimal("0.1"))
    exchange = Exchange(
        instruments=(instrument,),
        allocations={
            "alice": {"USD": Decimal(1000), "ABC": Decimal(0)},
            "bob": {"USD": Decimal(0), "ABC": Decimal(10)},
        },
    )
    auth = Authenticator(
        credentials={
            hashlib.sha256(token.encode()).hexdigest(): AuthenticatedIdentity(
                account, frozenset(grants)
            )
            for token, account, grants in [
                ("alice", "alice", list(Permission)),
                ("bob", "bob", list(Permission)),
                ("reader", "alice", [Permission.READ]),
                ("trader", "alice", [Permission.TRADE]),
            ]
        }
    )
    with TestClient(create_app(authenticator=auth, exchange=exchange)) as client:
        yield client


def headers(token="alice"):
    return {"Authorization": "Bearer " + token}


def body(side="buy", quantity="2", price="100", client=None):
    return {
        "instrument_id": "ABC-USD",
        "side": side,
        "quantity": quantity,
        "price": price,
        "client_order_id": client,
    }


def test_real_http_trade_and_anonymous_observations(api):
    sell = api.post("/orders", headers=headers("bob"), json=body("sell"))
    buy = api.post("/orders", headers=headers(), json=body())
    assert sell.status_code == buy.status_code == 201
    assert set(buy.json()) == {
        "order_id",
        "client_order_id",
        "accepted_at",
        "process_id",
    }
    balances = api.get("/balances", headers=headers()).json()["data"]
    assert {b["asset_id"]: Decimal(b["available"]) for b in balances} == {
        "USD": Decimal(800),
        "ABC": Decimal(2),
    }
    assert (
        api.get("/orders/" + buy.json()["order_id"], headers=headers()).json()["data"][
            "status"
        ]
        == "filled"
    )
    trade = api.get(
        "/trades?instrument_id=ABC-USD", headers={"Authorization": "invalid optional"}
    ).json()["data"][0]
    assert trade["maker_order_id"] == sell.json()["order_id"]
    assert "account_id" not in trade and "client_order_id" not in trade
    assert api.get("/book?instrument_id=ABC-USD").json()["data"]["asks"] == []
    assert api.get("/instruments").status_code == 200
    (taker_fill,) = api.get("/fills", headers=headers()).json()["data"]
    (maker_fill,) = api.get("/fills", headers=headers("bob")).json()["data"]
    assert (taker_fill["liquidity"], maker_fill["liquidity"]) == ("taker", "maker")
    assert taker_fill["trade_id"] == maker_fill["trade_id"] == trade["trade_id"]
    assert (
        api.delete("/orders/" + buy.json()["order_id"], headers=headers()).status_code
        == 409
    )


def test_client_lookup_lost_response_and_duplicate_no_effect(api):
    client = str(uuid4())
    api.post(
        "/orders", headers=headers(), json=body(client=client)
    )  # Simulate discarded response.
    lookup = api.get("/orders/client:" + client, headers=headers()).json()["data"]
    before = api.get("/account/snapshot", headers=headers()).json()
    assert api.post("/orders", headers=headers(), json=body(client=client)).json() == {
        "error": "duplicate_client_id"
    }
    assert api.get("/account/snapshot", headers=headers()).json() == before
    assert (
        api.get("/orders/" + lookup["order_id"], headers=headers("bob")).status_code
        == 404
    )
    assert api.delete(
        "/orders/" + lookup["order_id"], headers=headers("bob")
    ).json() == {"error": "order_not_found"}
    assert (
        api.get("/orders/client:" + client, headers=headers("bob")).status_code == 404
    )
    assert (
        api.delete("/orders/" + lookup["order_id"], headers=headers()).status_code
        == 200
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"price": 100.0},
        {"quantity": 2},
        {"price": "NaN"},
        {"quantity": "0"},
        {"price": "100.001"},
        {"client_order_id": "invalid"},
        {"type": "market"},
        {"account_id": "bob"},
        {"side": "invalid"},
        {"price": "1E+999999999"},
        {"quantity": "1e-999999999"},
        {"price": "1" * 60},
        {"price": "1_000"},
        {"price": " 100"},
        {"price": "+100"},
        {"price": "-100"},
        {"price": ".5"},
        {"quantity": "2."},
        {"price": "0100"},
    ],
)
def test_bad_requests_no_effect_or_input_echo(api, changes):
    before = api.get("/account/snapshot", headers=headers()).json()
    response = api.post("/orders", headers=headers(), json={**body(), **changes})
    assert response.status_code == 400
    assert set(response.json()) == {"error"}
    assert api.get("/account/snapshot", headers=headers()).json() == before


def test_permissions_and_rejections(api):
    assert (
        api.post("/orders", headers=headers("reader"), json=body()).status_code == 403
    )
    assert api.get("/balances", headers=headers("trader")).status_code == 403
    assert api.get("/orders").status_code == 401
    assert (
        api.post("/orders", headers=headers(), json=body(quantity="11")).status_code
        == 409
    )
    first = api.post("/orders", headers=headers(), json=body(quantity="7")).json()
    before = api.get("/balances", headers=headers()).json()
    assert (
        api.post("/orders", headers=headers(), json=body(quantity="4")).status_code
        == 409
    )
    assert api.get("/balances", headers=headers()).json() == before
    assert (
        api.delete("/orders/" + first["order_id"], headers=headers()).status_code == 200
    )


def test_pagination_scope_and_fill_watermark(api):
    for _ in range(3):
        assert (
            api.post("/orders", headers=headers(), json=body(quantity="1")).status_code
            == 201
        )
    first = api.get("/orders?limit=1", headers=headers()).json()
    assert first["next_cursor"]
    assert (
        len(
            api.get(
                "/orders", params={"cursor": first["next_cursor"]}, headers=headers()
            ).json()["data"]
        )
        == 2
    )
    assert (
        api.get(
            "/orders", params={"cursor": first["next_cursor"]}, headers=headers("bob")
        ).status_code
        == 400
    )
    assert api.get("/orders?limit=1001", headers=headers()).status_code == 400
    assert api.get("/fills?high_watermark=-1", headers=headers()).status_code == 400


def test_unconfigured_trading_preserves_health_and_identity(monkeypatch):
    monkeypatch.delenv("EXCHANGE_TRADING_CONFIG", raising=False)
    auth = Authenticator(
        credentials={
            hashlib.sha256(b"test").hexdigest(): AuthenticatedIdentity(
                "alice", frozenset(Permission)
            )
        }
    )
    with TestClient(create_app(authenticator=auth)) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/identity", headers=headers("test")).status_code == 200
        assert client.get("/book?instrument_id=ABC-USD").status_code == 503
        assert (
            client.post("/orders", headers=headers("test"), json=body()).status_code
            == 503
        )


def test_authentication_precedes_malformed_body(api):
    response = api.post(
        "/orders", content="{invalid JSON", headers={"Content-Type": "application/json"}
    )
    assert response.status_code == 401
    response = api.post(
        "/orders",
        content="{invalid JSON",
        headers={**headers(), "Content-Type": "application/json"},
    )
    assert response.status_code == 400
    assert response.json() == {"error": "invalid_request"}


def test_recent_trades_pages_keep_a_fixed_history_boundary(api):
    for _ in range(3):
        api.post("/orders", headers=headers("bob"), json=body("sell", quantity="1"))
        api.post("/orders", headers=headers(), json=body(quantity="1"))
    first = api.get("/trades?instrument_id=ABC-USD&limit=1").json()
    assert first["data"][0]["trade_id"] == "3"
    api.post("/orders", headers=headers("bob"), json=body("sell", quantity="1"))
    api.post("/orders", headers=headers(), json=body(quantity="1"))
    rest = api.get(
        "/trades", params={"instrument_id": "ABC-USD", "cursor": first["next_cursor"]}
    ).json()
    assert [t["trade_id"] for t in rest["data"]] == ["2", "1"]
    assert (
        api.get("/trades?instrument_id=ABC-USD&limit=1").json()["data"][0]["trade_id"]
        == "4"
    )


def test_hostile_amounts_are_rejected_without_blocking_the_exchange(api):
    for value in ("1E+999999999", "1E-999999999", "9" * 10_000):
        response = api.post("/orders", headers=headers(), json=body(price=value))
        assert response.json() == {"error": "invalid_order"}
    assert api.get("/book?instrument_id=ABC-USD").json()["data"]["bids"] == []


def test_book_and_balances_report_the_commit_they_describe(api):
    assert api.post("/orders", headers=headers(), json=body()).status_code == 201
    book = api.get("/book?instrument_id=ABC-USD").json()
    balances = api.get("/balances", headers=headers()).json()
    snapshot = api.get("/account/snapshot", headers=headers()).json()
    assert book["commit_id"] == book["data"]["sequence"] == snapshot["commit_id"]
    assert balances["commit_id"] == snapshot["commit_id"]
    assert balances["data"] == snapshot["balances"]
    baselines = snapshot["channel_baselines"]
    assert set(baselines) == {"orders", "fills"}
    assert all(type(value) is int for value in baselines.values())


def test_amounts_serialize_in_plain_decimal_notation():
    from virtual_exchange.serialization import wire

    assert wire([Decimal("5E-8"), Decimal("1E-10"), Decimal("1E+2")]) == [
        "0.00000005",
        "0.0000000001",
        "100",
    ]
