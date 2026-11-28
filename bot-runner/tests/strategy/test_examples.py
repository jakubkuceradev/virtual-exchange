"""The example strategies, called directly with hand-made contexts."""

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType

from bot_runner.host.loader import load_strategy_class
from bot_runner.strategy import Balances, Book, BookLevel, Context, Instrument

D = Decimal
EXAMPLES = Path(__file__).parents[2] / "examples"
QCX = Instrument("QCX-EUR", "QCX", "EUR", D("0.1"), D("0.001"))


def ctx(book: Book) -> Context:
    return Context(
        "alice",
        QCX,
        book,
        MappingProxyType({}),
        (),
        Balances(D("100000"), D("1")),
        datetime(2026, 11, 29, tzinfo=UTC),
        "exchange",
    )


def test_the_example_maker_starts_around_the_book_not_its_seed(tmp_path):
    maker = load_strategy_class((EXAMPLES / "market_maker.py").read_text(), tmp_path)
    book = Book((BookLevel(D("59317.0"), D("1")),), (BookLevel(D("59318.0"), D("1")),))
    started = maker().on_start(ctx(book))
    assert [o.price for o in started] == [D("59317.0"), D("59318.0")]
    # Only a market with no book yet leaves the seed price.
    empty = maker().on_start(ctx(Book((), ())))
    assert [o.price for o in empty] == [D("99.5"), D("100.5")]
