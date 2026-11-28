"""The strategy layer: pure records, actions, book and context."""

import dataclasses
from datetime import UTC, datetime
from decimal import Decimal
from types import MappingProxyType

import pytest

from bot_runner.strategy import (
    Balances,
    Book,
    BookLevel,
    Cancel,
    CancelAll,
    Context,
    Instrument,
    Place,
    Side,
)
from bot_runner.strategy.actions import normalize

INSTRUMENT = Instrument("ABC-USD", "ABC", "USD", Decimal("0.01"), Decimal("0.1"))


def test_book_properties():
    book = Book(
        (BookLevel(Decimal("99"), Decimal("2")),),
        (BookLevel(Decimal("101"), Decimal("3")),),
    )
    assert book.mid == Decimal("100")
    assert book.spread == Decimal("2")
    assert Book().mid is None and Book().best_bid is None


def test_instrument_alignment():
    assert INSTRUMENT.align_price(Decimal("99.999"), Side.BUY) == Decimal("99.99")
    assert INSTRUMENT.align_price(Decimal("99.991"), Side.SELL) == Decimal("100.00")
    assert INSTRUMENT.align_quantity(Decimal("1.29")) == Decimal("1.2")
    assert INSTRUMENT.is_aligned(Decimal("99.99"), Decimal("1.2"))
    assert not INSTRUMENT.is_aligned(Decimal("99.999"), Decimal("1"))
    assert not INSTRUMENT.is_aligned(Decimal("100"), Decimal("0"))


def test_normalize_actions():
    place = Place(Side.BUY, Decimal("1"), Decimal("1"))
    assert normalize(None) == []
    assert normalize(place) == [place]
    assert normalize((place, Cancel("x"), CancelAll())) == [
        place,
        Cancel("x"),
        CancelAll(),
    ]
    with pytest.raises(TypeError):
        normalize(["not an action"])


def test_places_get_distinct_client_ids():
    first = Place(Side.BUY, Decimal("1"), Decimal("1"))
    second = Place(Side.BUY, Decimal("1"), Decimal("1"))
    assert first.client_order_id != second.client_order_id


def test_context_is_read_only():
    ctx = Context(
        "bot",
        INSTRUMENT,
        Book(),
        MappingProxyType({}),
        (),
        Balances(Decimal(0), Decimal(0)),
        datetime.now(UTC),
    )
    with pytest.raises(dataclasses.FrozenInstanceError):
        ctx.balances = Balances(Decimal(1), Decimal(1))
    with pytest.raises(TypeError):
        ctx.open_orders["x"] = None
