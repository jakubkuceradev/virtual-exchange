"""Session pieces without a network: the mutable book, configuration, tokens."""

import asyncio
from decimal import Decimal

import pytest

from bot_runner.session import (
    CredentialError,
    OrderBook,
    SessionConfig,
    StaticToken,
    TokenDirectory,
)


def test_book_applies_absolute_levels_and_snapshots():
    book = OrderBook()
    book.replace(
        [{"price": "99", "quantity": "2"}, {"price": "98", "quantity": "1"}],
        [{"price": "101", "quantity": "3"}],
    )
    first = book.snapshot()
    version = book.version
    book.apply(
        [
            {"side": "buy", "price": "99", "quantity": "0"},
            {"side": "sell", "price": "100.5", "quantity": "1"},
        ]
    )
    assert book.version != version
    second = book.snapshot()
    assert first.mid == Decimal("100")  # snapshots never change afterwards
    assert second.best_bid.price == Decimal("98")
    assert [level.price for level in second.asks] == [Decimal("100.5"), Decimal("101")]


def test_ws_url_keeps_the_proxy_prefix_and_token_stays_hidden():
    assert SessionConfig("https://site/exchange/").ws_url == "wss://site/exchange/ws"
    assert SessionConfig("http://exchange:8000").ws_url == "ws://exchange:8000/ws"
    assert "s3cret" not in repr(StaticToken("s3cret"))


def test_token_directory_reads_per_account_files_and_refuses_unsafe_ids(tmp_path):
    (tmp_path / "acct-1").write_text("tok\n")
    tokens = TokenDirectory(tmp_path)
    assert asyncio.run(tokens.for_account("acct-1").token()) == "tok"
    for bad in ("../etc/passwd", ".hidden", "a/b", "", "missing"):
        with pytest.raises(CredentialError):
            tokens.for_account(bad)
