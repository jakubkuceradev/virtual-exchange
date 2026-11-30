import base64
import zlib
from collections import deque
from typing import Any

from data.config import COIN, SubscribeType
from data.streams.base import BaseStream

# (bids, asks); each side is [(px, sz), ...], best price first
type Book = tuple[list[tuple[str, str]], list[tuple[str, str]]]

SIDES = ("bids", "asks")
# l2 diffs kept for checks and replay: ~100 s at one diff per ~0.5 s,
# well over the ~10 s between l2Book snapshots without ``fast``
L2_HISTORY = 200


class OrderBookSnapshotStream(BaseStream):
    """Hyperliquid ``l2Book`` snapshots -> one Redis stream entry per snapshot."""

    FAST = True
    SUBSCRIBE_TYPE = SubscribeType.L2BOOK
    STREAM_KEY = "hyperliquid_ob_snapshot"

    def _book_flatten(self, ws_book: dict):
        # Hyperliquid sends levels as [bids, asks], best price first
        bids_prices = [a["px"] for a in ws_book["levels"][0]]
        bids_sizes = [(a["sz"], a["n"]) for a in ws_book["levels"][0]]
        bid_side = dict(zip(bids_prices, bids_sizes, strict=True))

        asks_prices = [a["px"] for a in ws_book["levels"][1]]
        asks_sizes = [(a["sz"], a["n"]) for a in ws_book["levels"][1]]
        ask_side = dict(zip(asks_prices, asks_sizes, strict=True))

        return {
            "coin": ws_book["coin"],
            "asks": ask_side,
            "bids": bid_side,
            "time": ws_book["time"],
        }

    def process(self, data: list[dict] | dict) -> list[dict]:
        if isinstance(data, dict):
            return [self._book_flatten(data)]
        else:
            return [self._book_flatten(d) for d in data]


class OrderBookDeltaStream(BaseStream):
    """Hyperliquid ``l2`` book updates -> one full-book Redis entry per update.

    ``l2`` sends a 20-level snapshot, then a diff about every 0.5 s. This
    stream applies each diff and writes the whole rebuilt book:
    ``{"coin", "time", "bids": {px: sz}, "asks": {px: sz}}``, best price first.
    Diffs carry no order counts, so records have no ``n``.

    Diffs have no sequence numbers, so a lost or misapplied diff would corrupt
    the book silently. The stream therefore also subscribes to ``l2Book``
    without ``fast`` (20 levels, every ~10 s) and compares each snapshot with
    the book it rebuilt for the same time. On a mismatch it rebuilds from the
    snapshot, replays the later diffs, and writes the corrected book again
    under the latest time; that entry supersedes the earlier one.
    """

    SUBSCRIBE_TYPE = SubscribeType.L2
    EXTRA_SUBSCRIPTIONS = (SubscribeType.L2BOOK,)
    STREAM_KEY = "hyperliquid_ob_snapshot_fast"

    def __init__(self, coin: str = COIN):
        super().__init__(coin)
        self.book: Book | None = None
        # (time, diff or None for a snapshot, book after it), oldest first
        self.history: deque[tuple[int, dict | None, Book]] = deque(maxlen=L2_HISTORY)
        # l2Book snapshots newer than the last l2 update, keyed by time
        self.pending: dict[int, Book] = {}
        self.checks_passed = self.resyncs = 0

    def reset(self) -> None:
        self.book = None
        self.history.clear()
        self.pending.clear()

    def process(self, data: dict) -> list[dict]:
        if "s" in data:
            # first message of every subscription: start over
            snapshot = data["s"]
            self.book = self._levels(snapshot["levels"])
            self.history.clear()
            self.history.append((snapshot["time"], None, self.book))
            self.pending.clear()
            return [self._book_record(snapshot["time"], self.book)]

        if self.book is None:
            raise RuntimeError("l2 diff received before the l2 snapshot")
        diff = self._decode_diff(data)
        self.book = self._apply(self.book, diff)
        self.history.append((diff["t"], diff, self.book))
        records = [self._book_record(diff["t"], self.book)]
        for time in sorted(t for t in self.pending if t <= diff["t"]):
            records += self._check(time, self.pending.pop(time))
        return records

    def process_extra(self, channel: str, data: Any) -> list[dict]:
        # only l2Book is subscribed besides l2
        if not self.history:
            return []
        snapshot = self._levels(data["levels"])
        if data["time"] > self.history[-1][0]:
            # the l2 update for this time has not arrived yet
            self.pending[data["time"]] = snapshot
            return []
        return self._check(data["time"], snapshot)

    def _levels(self, ws_levels: list[list[dict]]) -> Book:
        """``WsBook.levels`` -> ``Book``; drops ``n``, which diffs do not carry."""
        bids, asks = ([(lv["px"], lv["sz"]) for lv in side] for side in ws_levels)
        return bids, asks

    def _decode_diff(self, data: dict) -> dict:
        """``{"u": WsL2Diff}`` or ``{"c": base64(raw DEFLATE(JSON))}`` -> WsL2Diff."""
        if "u" in data:
            return data["u"]
        raw = zlib.decompress(base64.b64decode(data["c"]), wbits=-15)
        return self.decoder.decode(raw)

    def _apply(self, book: Book, diff: dict) -> Book:
        """Apply one ``WsL2Diff`` to ``book`` and return the new book.

        ``r`` holds indexes into the previous book, so removals go first; ``l``
        then sets levels by price. A price in both is a size change.
        """
        new_sides = []
        for name, levels, updates, removed in zip(
            SIDES, book, diff["l"], diff["r"], strict=True
        ):
            removed = set(removed)
            kept = {px: sz for i, (px, sz) in enumerate(levels) if i not in removed}
            for update in updates:
                kept[update["p"]] = update["s"]
            new_sides.append(
                sorted(
                    kept.items(), key=lambda lv: float(lv[0]), reverse=name == "bids"
                )
            )
        bids, asks = new_sides
        return bids, asks

    def _book_record(self, time: int, book: Book) -> dict:
        return {
            "coin": self.coin,
            "time": time,
            **{name: dict(side) for name, side in zip(SIDES, book, strict=True)},
        }

    def _check(self, time: int, snapshot: Book) -> list[dict]:
        """Compare an ``l2Book`` snapshot with the rebuilt book at ``time``."""
        if time < self.history[0][0]:
            self.logger.warning(
                "cannot check l2Book at %d: older than kept l2 history (from %d)",
                time,
                self.history[0][0],
            )
            return []
        # the book at ``time`` is the one after the last update at or before it
        rebuilt = next(book for t, _, book in reversed(self.history) if t <= time)
        if rebuilt == snapshot:
            self.checks_passed += 1
            self.logger.debug("l2Book check at %d passed", time)
            return []

        self.resyncs += 1
        self.logger.error(
            "rebuilt book differs from l2Book at %d (resync #%d, %d checks passed "
            "before); rebuilt=%.500r l2Book=%.500r",
            time,
            self.resyncs,
            self.checks_passed,
            rebuilt,
            snapshot,
        )
        later = [(t, diff) for t, diff, _ in self.history if t > time]
        book = snapshot
        self.history.clear()
        self.history.append((time, None, book))
        for t, diff in later:
            book = self._apply(book, diff)
            self.history.append((t, diff, book))
        self.book = book
        return [self._book_record(self.history[-1][0], self.book)]
