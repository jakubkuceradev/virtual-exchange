"""Public market data from another venue, shared by the sessions of one engine.

The engine's reader publishes the newest book and each trade; every session
reads the book and the trades it has not delivered yet. While the newest book
is younger than ``FRESH_FOR``, sessions show strategies this market instead of
the exchange's own book and trades; once it goes stale they fall back to the
exchange, and return when fresh data arrives.
"""

from collections import deque
from datetime import UTC, datetime, timedelta

from bot_runner.strategy.book import Book
from bot_runner.strategy.types import Trade

#: How long a book counts as current; the source updates it every ~0.5 s.
FRESH_FOR = timedelta(seconds=5)
#: Trades kept for sessions that have not delivered them yet.
MAX_TRADES = 1000


class ExternalMarket:
    def __init__(self, source: str) -> None:
        #: Names the venue, e.g. ``hyperliquid``; strategies see it as
        #: ``ctx.market_source`` while this market is in use.
        self.source = source
        self.book: Book | None = None
        #: When the venue produced the newest book.
        self.book_at: datetime | None = None
        #: Counts book updates, so sessions can tell a new book from a seen one.
        self.book_version = 0
        #: Counts trades; ``trades_after`` gives those after a session's last.
        self.trade_count = 0
        self._trades: deque[tuple[int, Trade]] = deque(maxlen=MAX_TRADES)

    def publish_book(self, book: Book, at: datetime) -> None:
        self.book, self.book_at = book, at
        self.book_version += 1

    def publish_trade(self, trade: Trade) -> None:
        self.trade_count += 1
        self._trades.append((self.trade_count, trade))

    def fresh(self, now: datetime | None = None) -> bool:
        if self.book is None or self.book_at is None:
            return False
        return (now or datetime.now(UTC)) - self.book_at < FRESH_FOR

    def trades_after(self, count: int) -> list[tuple[int, Trade]]:
        return [(n, trade) for n, trade in self._trades if n > count]
