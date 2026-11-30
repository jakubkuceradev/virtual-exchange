"""Several instruments on one exchange: shared balances, separate books."""

import json
from decimal import Decimal

import pytest

from virtual_exchange.exchange import Exchange
from virtual_exchange.exchange.configuration import TradingConfigurationError
from virtual_exchange.exchange.ledger import InsufficientFunds
from virtual_exchange.exchange.service import TradingError
from virtual_exchange.exchange.store import Store, StoreConflict
from virtual_exchange.types import (
    AuthenticatedIdentity,
    Funding,
    Instrument,
    LimitOrder,
    OrderSide,
    Permission,
)

D = Decimal
QC = Instrument("QC-EUR", "QC", "EUR", D("0.01"), D("0.1"))
QCX = Instrument("QCX-EUR", "QCX", "EUR", D("0.1"), D("0.001"))
ALLOCATIONS = {
    "alice": {"EUR": D("1000")},
    "bob": {"QC": D("10"), "QCX": D("1")},
    "mm": {},
}
OBSERVER = AuthenticatedIdentity("website", frozenset({Permission.OBSERVE_ACCOUNTS}))


@pytest.fixture
def anyio_backend():
    return "asyncio"


def who(account: str) -> AuthenticatedIdentity:
    return AuthenticatedIdentity(
        account, frozenset({Permission.READ, Permission.TRADE})
    )


def order(instrument: str, side: OrderSide, price: str, quantity: str) -> LimitOrder:
    return LimitOrder(instrument, side, D(price), D(quantity))


def exchange(
    store: Store | None = None, instruments=(QC, QCX), allocations=ALLOCATIONS
) -> Exchange:
    return Exchange(
        instruments=instruments,
        allocations=allocations,
        funding={"mm": Funding.UNLIMITED},
        store=store,
    )


async def balances(ex: Exchange, account: str) -> dict[str, tuple[Decimal, Decimal]]:
    return {
        b.asset_id: (b.available, b.reserved)
        for b in await ex.get_balances(identity=who(account))
    }


@pytest.mark.anyio
async def test_one_cash_balance_pays_for_both_instruments():
    ex = exchange()
    await ex.submit_order(
        identity=who("bob"), order=order("QC-EUR", OrderSide.SELL, "100", "2")
    )
    await ex.submit_order(
        identity=who("bob"), order=order("QCX-EUR", OrderSide.SELL, "500", "1")
    )
    await ex.submit_order(
        identity=who("alice"), order=order("QC-EUR", OrderSide.BUY, "100", "2")
    )
    # 200 EUR spent on QC; 800 left, enough for 1 QCX at 500 but not 2.
    with pytest.raises(InsufficientFunds):
        await ex.submit_order(
            identity=who("alice"), order=order("QCX-EUR", OrderSide.BUY, "500", "2")
        )
    await ex.submit_order(
        identity=who("alice"), order=order("QCX-EUR", OrderSide.BUY, "500", "1")
    )
    assert await balances(ex, "alice") == {
        "EUR": (D("300.0000"), D("0.0000")),
        "QC": (D("2.0"), D("0.0")),
        "QCX": (D("1.000"), D("0.000")),
    }
    assert (await balances(ex, "bob"))["EUR"] == (D("700.0000"), D("0.0000"))


@pytest.mark.anyio
async def test_a_resting_order_holds_cash_another_instrument_cannot_use():
    ex = exchange()
    await ex.submit_order(
        identity=who("alice"), order=order("QCX-EUR", OrderSide.BUY, "900", "1")
    )
    assert (await balances(ex, "alice"))["EUR"] == (D("100.0000"), D("900.0000"))
    with pytest.raises(InsufficientFunds):
        await ex.submit_order(
            identity=who("alice"), order=order("QC-EUR", OrderSide.BUY, "101", "1")
        )


@pytest.mark.anyio
async def test_books_are_separate_and_trade_ids_are_shared():
    ex = exchange()
    for instrument, price in (("QC-EUR", "100"), ("QCX-EUR", "500"), ("QC-EUR", "101")):
        quantity = "1" if instrument == "QC-EUR" else "0.5"
        await ex.submit_order(
            identity=who("bob"),
            order=order(instrument, OrderSide.SELL, price, quantity),
        )
        await ex.submit_order(
            identity=who("alice"),
            order=order(instrument, OrderSide.BUY, price, quantity),
        )
    qc = await ex.list_trades(instrument_id="QC-EUR")
    qcx = await ex.list_trades(instrument_id="QCX-EUR")
    assert [t.trade_id for t in qc["data"]] == ["3", "1"]  # newest first
    assert [t.trade_id for t in qcx["data"]] == ["2"]
    assert (await ex.get_order_book(instrument_id="QCX-EUR")).instrument_id == "QCX-EUR"
    candles = await ex.get_candles(instrument_id="QC-EUR")
    assert (candles["instrument_id"], candles["through_trade_id"]) == ("QC-EUR", "3")
    for call in (ex.get_order_book, ex.list_trades, ex.get_candles):
        with pytest.raises(TradingError, match="invalid_instrument"):
            await call(instrument_id="NOPE")


@pytest.mark.anyio
async def test_market_channels_are_per_instrument():
    ex = exchange()
    with pytest.raises(TradingError, match="invalid_channels"):
        await ex.subscribe(channels=frozenset({"book"}))
    qc = await ex.subscribe(channels=frozenset({"book:QC-EUR", "trades:QC-EUR"}))
    channels = {json.loads(frame)["channel"] for frame in qc.initial}
    assert channels == {"control", "book:QC-EUR"}
    await ex.submit_order(
        identity=who("bob"), order=order("QCX-EUR", OrderSide.SELL, "500", "1")
    )
    await ex.submit_order(
        identity=who("bob"), order=order("QC-EUR", OrderSide.SELL, "100", "1")
    )
    update = json.loads(await qc.receive())
    assert (update["channel"], update["sequence"]) == ("book:QC-EUR", 1)


@pytest.mark.anyio
async def test_observations_report_every_asset():
    ex = exchange()
    await ex.submit_order(
        identity=who("mm"), order=order("QCX-EUR", OrderSide.SELL, "500", "1")
    )
    await ex.submit_order(
        identity=who("alice"), order=order("QCX-EUR", OrderSide.BUY, "500", "1")
    )
    _, rows = await ex.list_accounts(identity=OBSERVER)
    totals = {row.account_id: row.totals for row in rows}
    assert totals["mm"] == {"EUR": D("500.0000"), "QC": D("0.0"), "QCX": D("-1.000")}
    assert totals["alice"]["QCX"] == D("1.000")
    assert [i.instrument_id for i in await ex.list_instruments()] == [
        "QC-EUR",
        "QCX-EUR",
    ]


@pytest.mark.anyio
async def test_a_restart_restores_both_books_and_an_instrument_can_be_added(tmp_path):
    Store.create(tmp_path)
    qc_only = {**ALLOCATIONS, "bob": {"QC": D("10")}}
    ex = exchange(Store.open(tmp_path), instruments=(QC,), allocations=qc_only)
    await ex.submit_order(
        identity=who("bob"), order=order("QC-EUR", OrderSide.SELL, "100", "3")
    )
    await ex.submit_order(
        identity=who("alice"), order=order("QC-EUR", OrderSide.BUY, "100", "1")
    )
    ex.close()

    # Adding QCX makes EUR's unit finer; stored balances keep their meaning.
    ex = exchange(Store.open(tmp_path))
    assert (await balances(ex, "alice"))["EUR"] == (D("900.0000"), D("0.0000"))
    book = await ex.get_order_book(instrument_id="QC-EUR")
    assert [(lv.price, lv.quantity) for lv in book.asks] == [(D("100.00"), D("2.0"))]
    # Starting balances apply only to new accounts, so bob has no QCX: the
    # unlimited market maker sells it.
    with pytest.raises(InsufficientFunds):
        await ex.submit_order(
            identity=who("bob"), order=order("QCX-EUR", OrderSide.SELL, "500", "1")
        )
    await ex.submit_order(
        identity=who("mm"), order=order("QCX-EUR", OrderSide.SELL, "500", "1")
    )
    await ex.submit_order(
        identity=who("alice"), order=order("QCX-EUR", OrderSide.BUY, "500", "1")
    )
    trades = await ex.list_trades(instrument_id="QCX-EUR")
    assert [t.trade_id for t in trades["data"]] == ["2"]  # continues the shared IDs
    ex.close()

    # Reopening preserves negative settled balances of unlimited accounts.
    reopened = exchange(Store.open(tmp_path))
    assert (await balances(reopened, "mm")) == {
        "EUR": (D("500.0000"), D("0.0000")),
        "QC": (D("0.0"), D("0.0")),
        "QCX": (D("-1.000"), D("0.000")),
    }
    reopened.close()

    with pytest.raises(StoreConflict, match="QCX-EUR was removed"):
        exchange(Store.open(tmp_path), instruments=(QC,), allocations=qc_only)


def test_corrupted_negative_funded_balance_is_refused_on_restart(tmp_path):
    import sqlite3

    from virtual_exchange.exchange.store import StoreError

    Store.create(tmp_path)
    ex = exchange(Store.open(tmp_path))
    ex.close()

    with sqlite3.connect(Store.path(tmp_path)) as db:
        db.execute(
            "UPDATE balances SET amount = '-1.00' WHERE account_id = 'alice' AND asset = 'EUR'"
        )
    with pytest.raises(StoreError):
        exchange(Store.open(tmp_path))


def test_schema_version_two_store_is_refused(tmp_path):
    import sqlite3

    from virtual_exchange.exchange.store import StoreError

    Store.create(tmp_path)
    with sqlite3.connect(Store.path(tmp_path)) as db:
        db.execute("PRAGMA user_version = 2")
    with pytest.raises(StoreError, match="schema version 2"):
        Store.open(tmp_path)


def test_the_configuration_lists_instruments_and_balances_by_asset(tmp_path):
    path = tmp_path / "trading.json"
    instrument = {
        "instrument_id": "QC-EUR",
        "base_asset": "QC",
        "quote_asset": "EUR",
        "price_increment": "0.01",
        "quantity_increment": "0.1",
    }
    config = {
        "version": 2,
        "instruments": [instrument],
        "accounts": {
            "alice": {"balances": {"EUR": "1000"}},
            "mm": {"funding": "unlimited"},
        },
    }
    path.write_text(json.dumps(config))
    from virtual_exchange.exchange.configuration import load_config

    instruments, allocations, funding = load_config(path)
    assert instruments == (QC,)
    assert allocations == {"alice": {"EUR": D("1000")}, "mm": {}}
    assert funding["mm"] is Funding.UNLIMITED
    for broken in (
        {**config, "version": 1},
        {**config, "instruments": []},
        {**config, "instruments": [instrument, instrument]},
        {**config, "accounts": {"alice": {"balances": {"USD": "1"}}}},
    ):
        path.write_text(json.dumps(broken))
        with pytest.raises(TradingConfigurationError):
            load_config(path)


def test_market_data_routes_and_channels_require_an_instrument():
    from fastapi.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect

    from virtual_exchange.api import create_app
    from virtual_exchange.auth import Authenticator

    app = create_app(authenticator=Authenticator(credentials={}), exchange=exchange())
    with TestClient(app) as api:
        for route in ("/book", "/trades", "/candles"):
            missing = api.get(route)
            assert (missing.status_code, missing.json()) == (
                400,
                {"error": "invalid_request"},
            )
            unknown = api.get(route, params={"instrument_id": "NOPE"})
            assert unknown.json() == {"error": "invalid_instrument"}
            known = api.get(route, params={"instrument_id": "QCX-EUR"})
            assert known.status_code == 200
        listed = api.get("/instruments").json()["data"]
        assert [i["instrument_id"] for i in listed] == ["QC-EUR", "QCX-EUR"]
        with api.websocket_connect("/ws") as socket:
            socket.send_json({"type": "subscribe", "channels": ["book"]})
            with pytest.raises(WebSocketDisconnect) as closed:
                socket.receive_json()
            assert closed.value.code == 1008
        with api.websocket_connect("/ws") as socket:
            socket.send_json({"type": "subscribe", "channels": ["book:QCX-EUR"]})
            control = socket.receive_json()
            assert control["payload"]["channels"] == {"book:QCX-EUR": 0}
            assert socket.receive_json()["channel"] == "book:QCX-EUR"
