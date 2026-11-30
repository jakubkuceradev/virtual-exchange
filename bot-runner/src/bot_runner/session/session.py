"""A session: one bot trading one account, around a strategy host.

It owns the exchange connection, synchronisation, the event loop and order
execution, and asks its ``StrategyHost`` what to do. Strategies only see a
read-only ``Context`` and return actions. An ``Engine`` runs many sessions in
one process; ``Session.run`` runs a single one on its own.

Lifecycle of one connection:

1. subscribe to ``book``, ``trades``, ``orders`` and ``fills`` on ``/ws``;
2. build the book from the stream's snapshot, then read ``/account/snapshot``
   (balances and orders at commit S) and skip private updates up to S;
3. send ``Started`` once (first connection) and ``BookChanged``;
4. handle events until the stream ends, a sequence gap or exchange restart is
   seen, or no message arrives for 30 s; then reconnect with backoff and
   resynchronise. Refused credentials stop the session instead.

Events run one at a time; each event's actions execute in order before the
next event, so the state a strategy saw never changes underneath its actions.
With ``SessionConfig.action_latency`` the actions wait a random time first.
"""

import asyncio
import logging
import math
import random
import signal
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from types import MappingProxyType

import httpx2

from bot_runner.host.base import HostError, StrategyHost
from bot_runner.host.events import (
    BookChanged,
    Event,
    Filled,
    OrderChanged,
    Rejected,
    Started,
    TimerFired,
    TradeHappened,
)
from bot_runner.session.config import SessionConfig
from bot_runner.session.credentials import CredentialProvider
from bot_runner.session.external_market import ExternalMarket
from bot_runner.session.order_book import OrderBook
from bot_runner.strategy.actions import Action, Cancel, CancelAll, Place
from bot_runner.strategy.book import Book
from bot_runner.strategy.context import Context
from bot_runner.strategy.types import Balances, Fill, Instrument, Order, Side, Trade
from bot_runner.transport.exchange_comm import (
    AccountSnapshot,
    ExchangeComm,
    ExchangeRejected,
    ExchangeUnavailable,
    RateLimiter,
)
from bot_runner.transport.stream import (
    Message,
    Sequences,
    Stream,
    StreamLost,
    StreamRejected,
)

LIVENESS_TIMEOUT = 30.0  # the exchange sends a heartbeat every 10 s
#: Seconds between checks of the external market, when there is one.
MARKET_CHECK_INTERVAL = 0.1
SUBMIT_ATTEMPTS = 3
EXIT_TIMEOUT = 10.0


class FatalError(Exception):
    """A configuration problem reconnecting cannot fix."""


def install_stop_signals(stop: Callable[[], None]) -> None:
    """Call ``stop`` on SIGINT/SIGTERM; one owner per process should do this."""
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop)
        except NotImplementedError, RuntimeError:
            pass  # not the main thread, or no signal support here


class Session:
    def __init__(
        self,
        host: StrategyHost,
        config: SessionConfig,
        credentials: CredentialProvider,
        *,
        transport: httpx2.AsyncBaseTransport | None = None,
        market: ExternalMarket | None = None,
    ) -> None:
        self.host = host
        self.config = config
        self.logger = logging.getLogger(f"bot_runner.session.{config.name}")
        self._credentials = credentials
        self._token: str | None = None
        self.account_id: str | None = None
        self.instrument: Instrument | None = None
        self.book = OrderBook()

        #: Open orders by order ID, as last seen on the orders channel.
        self.open_orders: dict[str, Order] = {}
        #: Accepted orders not yet seen on the orders channel, by order ID.
        self.unconfirmed: dict[str, Place] = {}
        self.balances = Balances(Decimal(0), Decimal(0))
        self._transport = transport
        self._book_view: tuple[int, Book] | None = None
        self._rest: ExchangeComm | None = None
        self._stream: Stream | None = None
        # Created here so a stop() before run_async() starts is not lost.
        self._stop = asyncio.Event()
        #: Public market data from another venue, used while it is fresh.
        self._market = market
        self._external = False  # strategies currently see ``_market``
        self._delivered_book = 0  # the market's book_version last delivered
        self._delivered_trades = 0  # the market's trade_count last delivered
        #: Set once the first synchronisation finished and ``on_start`` ran:
        #: the bot is up. Stays set across later reconnects.
        self.started = asyncio.Event()
        self._started = False
        self._connection_synced = False
        self._process_id: str | None = None
        self._synced_commit = 0
        self._sequences: Sequences | None = None
        self._cancelling: set[str] = set()

    def context(self) -> Context:
        """A read-only snapshot of the state strategies may see."""
        if self._book_view is None or self._book_view[0] != self.book.version:
            self._book_view = (self.book.version, self.book.snapshot())
        exchange_book = self._book_view[1]
        market = self._market if self._external else None
        if market is not None and market.book is not None:
            book, source = market.book, market.source
        else:
            book, source = exchange_book, "exchange"
        return Context(
            account_id=self.account_id,
            instrument=self.instrument,
            book=book,
            open_orders=MappingProxyType(dict(self.open_orders)),
            pending=tuple(self.unconfirmed.values()),
            balances=self.balances,
            now=datetime.now(UTC),
            market_source=source,
            exchange_book=exchange_book,
        )

    # ---- Running ---------------------------------------------------------

    def run(self) -> None:
        """Run this session alone until SIGINT/SIGTERM, ``stop()`` or refusal."""

        async def main() -> None:
            install_stop_signals(self.stop)
            await self.run_async()

        asyncio.run(main())

    def stop(self) -> None:
        self._stop.set()
        if self._stream is not None:
            self._stream.interrupt()

    async def run_async(self) -> None:
        """Run until stopped or refused; installs no signal handlers."""
        if self._stop.is_set():
            return
        token = await self._credentials.token()
        self._token = token
        async with httpx2.AsyncClient(
            base_url=self.config.exchange_url,
            headers={"Authorization": f"Bearer {token}"},
            timeout=self.config.request_timeout,
            transport=self._transport,
        ) as client:
            limiter = RateLimiter(self.config.max_requests_per_second)
            self._rest = ExchangeComm(client, limiter)
            try:
                await self._supervise()
            finally:
                if self.config.cancel_on_exit:
                    await self._cancel_on_exit()
                self._rest = None

    async def _supervise(self) -> None:
        failures = 0
        while not self._stop.is_set():
            self._connection_synced = False
            try:
                await self._connection()
                if self._stop.is_set():
                    return
                raise StreamLost("stream ended")
            except (StreamRejected, FatalError, HostError) as error:
                self.logger.error("%s; stopping", error)
                raise
            except ExchangeRejected as error:
                if error.status in (401, 403):
                    self.logger.error("credentials refused (%s); stopping", error.code)
                    raise
                problem: Exception = error
            except Exception as error:
                problem = error
            # Back off from the first retry again after any connection that synced.
            failures = 1 if self._connection_synced else failures + 1
            delay = min(30.0, 0.25 * 2**failures) * random.uniform(0.5, 1.0)
            expected = (StreamLost, ExchangeUnavailable, ExchangeRejected, OSError)
            self.logger.warning(
                "disconnected (%s); retrying in %.1f s",
                problem,
                delay,
                # Unexpected failures (handshake errors, bugs) keep their traceback.
                exc_info=not isinstance(problem, expected + (TimeoutError,)),
            )
            try:
                await asyncio.wait_for(self._stop.wait(), delay)
            except TimeoutError:
                pass

    async def _connection(self) -> None:
        if self.instrument is None:
            await self._bootstrap()
        channels = (self._book_channel, self._trades_channel, "orders", "fills")
        async with Stream(self.config.ws_url, channels, self._token) as stream:
            self._stream = stream
            try:
                if await self._sync(stream):
                    await self._loop(stream)
            finally:
                self._stream = None

    async def _bootstrap(self) -> None:
        self.account_id = await self._rest.identity()
        instruments = await self._rest.instruments()
        wanted = self.config.instrument_id
        matches = [i for i in instruments if wanted in (None, i.instrument_id)]
        if not matches:
            raise FatalError(f"the exchange does not list {wanted}")
        self.instrument = matches[0]
        # Market channels are per instrument; orders and fills are account-wide.
        self._book_channel = f"book:{self.instrument.instrument_id}"
        self._trades_channel = f"trades:{self.instrument.instrument_id}"
        self.logger.info(
            "account %s trading %s", self.account_id, self.instrument.instrument_id
        )

    async def _sync(self, stream: Stream) -> bool:
        """Book from the stream snapshot, account from REST. False on stop."""
        first = await stream.get(LIVENESS_TIMEOUT)
        if first is None:
            return False
        if (first.channel, first.type) != ("control", "subscribed"):
            raise StreamLost(f"expected subscribed, got {first.type}")
        sequences = Sequences(first.payload["channels"])
        bids = asks = None
        while True:
            message = await stream.get(LIVENESS_TIMEOUT)
            if message is None:
                return False
            if message.channel != self._book_channel:
                raise StreamLost(f"unexpected {message.channel} before the snapshot")
            if message.type == "snapshot":
                bids, asks = message.payload["bids"], message.payload["asks"]
            elif message.type == "snapshot_end":
                break
        if bids is None:
            raise StreamLost("book snapshot missing")
        self.book.replace(bids, asks)

        # Subscribed first, so nothing committed after S can be missed.
        account = await self._rest.account_snapshot(self.instrument.instrument_id)
        if account.process_id != first.process_id:
            raise StreamLost("the exchange restarted during synchronisation")
        changed = self._apply_account(account)
        self._process_id = first.process_id
        self._synced_commit = account.commit_id
        self._sequences = sequences
        self._connection_synced = True
        self.logger.info(
            "synchronised at commit %d: %d open orders, cash %s, position %s",
            account.commit_id,
            len(self.open_orders),
            self.balances.cash,
            self.balances.position,
        )
        self._choose_market()
        if not self._started:
            self._started = True
            await self._dispatch(Started())
        for order in changed:
            await self._dispatch(OrderChanged(order))
        await self._dispatch(BookChanged())
        if self._external:
            self._delivered_book = self._market.book_version
        self.started.set()
        return True

    def _apply_account(self, account: AccountSnapshot) -> list[Order]:
        """Replace account state; return tracked orders that changed meanwhile."""
        known = {oid: o.commit_version for oid, o in self.open_orders.items()}
        known.update(dict.fromkeys(self.unconfirmed, -1))
        self.balances = Balances(
            account.totals.get(self.instrument.quote_asset, Decimal(0)),
            account.totals.get(self.instrument.base_asset, Decimal(0)),
        )
        self.open_orders = {o.order_id: o for o in account.orders if o.is_open}
        self.unconfirmed.clear()  # anything accepted before S is in the snapshot
        self._cancelling.clear()
        return [
            order
            for order in account.orders
            if order.order_id in known and order.commit_version > known[order.order_id]
        ]

    async def _loop(self, stream: Stream) -> None:
        loop = asyncio.get_running_loop()
        interval = self.host.timer_interval
        if interval is not None and (
            isinstance(interval, bool)
            or not isinstance(interval, int | float)
            or not math.isfinite(interval)
            or interval <= 0
        ):
            raise FatalError("timer_interval must be a positive finite number or None")
        last_message = loop.time()
        next_timer = loop.time() + interval if interval else None
        while True:
            timeout = LIVENESS_TIMEOUT - (loop.time() - last_message)
            if next_timer is not None:
                timeout = min(timeout, next_timer - loop.time())
            if self._market is not None:
                timeout = min(timeout, MARKET_CHECK_INTERVAL)
            if timeout > 0:
                try:
                    batch = [await stream.get(timeout), *stream.drain()]
                except TimeoutError:
                    batch = []
            else:
                await asyncio.sleep(0)
                batch = stream.drain()
            if batch:
                last_message = loop.time()
            elif loop.time() - last_message >= LIVENESS_TIMEOUT:
                raise StreamLost(f"no message for {LIVENESS_TIMEOUT:.0f} s")

            exchange_book_changed = False
            for message in batch:
                if message is None:
                    return
                exchange_book_changed |= await self._handle(message)
            book_changed = await self._follow_market()
            if book_changed or (exchange_book_changed and not self._external):
                await self._dispatch(BookChanged())
            if next_timer is not None and loop.time() >= next_timer:
                next_timer = loop.time() + interval
                await self._dispatch(TimerFired())

    def _choose_market(self) -> bool:
        """Use the external market while it is fresh; True if that changed."""
        external = self._market is not None and self._market.fresh()
        if external == self._external:
            return False
        self._external = external
        if external:
            # Trades from before the switch are history, not news.
            self._delivered_trades = self._market.trade_count
        self.logger.info(
            "market data from %s", self._market.source if external else "the exchange"
        )
        return True

    async def _follow_market(self) -> bool:
        """Switch market source if needed and deliver new external trades.

        Returns True when the book strategies see changed: a new external
        book, or a switch in either direction.
        """
        switched = self._choose_market()
        if not self._external:
            return switched
        market = self._market
        for count, trade in market.trades_after(self._delivered_trades):
            self._delivered_trades = count
            await self._dispatch(TradeHappened(trade))
        if market.book_version != self._delivered_book:
            self._delivered_book = market.book_version
            return True
        return switched

    async def _handle(self, message: Message) -> bool:
        """Apply one message and dispatch its events; True if the book changed."""
        if message.process_id != self._process_id:
            raise StreamLost("the exchange restarted")
        if message.channel == "control":
            if message.type == "heartbeat":
                self._sequences.check(message.payload["channels"])
            return False
        if message.type != "update":
            raise StreamLost(f"unexpected {message.type} on {message.channel}")
        self._sequences.advance(message)
        if message.channel == self._book_channel:
            self.book.apply(message.payload)
            return True
        if message.channel == self._trades_channel:
            if not self._external:
                for raw in message.payload:
                    await self._dispatch(TradeHappened(Trade.from_wire(raw)))
        elif message.commit_id <= self._synced_commit:
            pass  # already part of the account snapshot
        elif message.channel == "orders":
            for raw in self._mine(message.payload):
                order = Order.from_wire(raw)
                if self._track(order):
                    await self._dispatch(OrderChanged(order))
        elif message.channel == "fills":
            for raw in self._mine(message.payload):
                fill = Fill.from_wire(raw)
                self._settle(fill)
                await self._dispatch(Filled(fill))
        return False

    def _mine(self, records: list[dict]) -> list[dict]:
        """The account's orders or fills on this session's instrument only."""
        return [
            r for r in records if r["instrument_id"] == self.instrument.instrument_id
        ]

    def _track(self, order: Order) -> bool:
        current = self.open_orders.get(order.order_id)
        if current is not None and current.commit_version > order.commit_version:
            return False
        self.unconfirmed.pop(order.order_id, None)
        if order.is_open:
            self.open_orders[order.order_id] = order
        else:
            self.open_orders.pop(order.order_id, None)
            self._cancelling.discard(order.order_id)
        return True

    def _settle(self, fill: Fill) -> None:
        cash = fill.price * fill.quantity
        if fill.side is Side.BUY:
            cash, quantity = -cash, fill.quantity
        else:
            quantity = -fill.quantity
        self.balances = Balances(
            self.balances.cash + cash, self.balances.position + quantity
        )

    # ---- Actions -----------------------------------------------------------

    async def _dispatch(self, event: Event) -> None:
        actions = await self.host.call(event, self.context())
        if actions and self.config.action_latency is not None:
            # Events queue meanwhile, so the next callback sees what arrived.
            await asyncio.sleep(random.uniform(*self.config.action_latency))
        for action in actions:
            await self._execute(action)

    async def _execute(self, action: Action) -> None:
        match action:
            case Place():
                await self._place(action)
            case Cancel(order_id=order_id):
                await self._cancel(order_id)
            case CancelAll():
                for order_id in [*self.open_orders, *self.unconfirmed]:
                    await self._cancel(order_id)

    async def _reject(self, action: Action, error: str) -> None:
        await self.host.call(Rejected(action, error), self.context())

    async def _place(self, order: Place) -> None:
        if not self.instrument.is_aligned(order.price, order.quantity):
            await self._reject(order, "not_aligned_to_increments")
            return
        for attempt in range(SUBMIT_ATTEMPTS):
            try:
                order_id = await self._rest.place(self.instrument.instrument_id, order)
            except ExchangeRejected as error:
                if error.code != "duplicate_client_id" or attempt == 0:
                    await self._reject(order, error.code)
                    return
                # An earlier attempt with this client ID was accepted.
                found = await self._rest.order_by_client(order.client_order_id)
                if (
                    found is not None
                    and found.is_open
                    and found.order_id not in self.open_orders
                ):
                    self.unconfirmed[found.order_id] = order
                return
            except ExchangeUnavailable as error:
                # The order may have been accepted: look before resubmitting the
                # same client ID, never a new one.
                self.logger.warning("submission %s uncertain: %s", order, error)
                try:
                    found = await self._rest.order_by_client(order.client_order_id)
                except ExchangeUnavailable:
                    continue
                if found is not None:
                    if found.is_open and found.order_id not in self.open_orders:
                        self.unconfirmed[found.order_id] = order
                    return
                continue
            self.unconfirmed[order_id] = order
            return
        # Resynchronising after reconnect settles whether it was accepted.
        raise ExchangeUnavailable(f"could not submit {order.client_order_id}")

    async def _cancel(self, order_id: str) -> None:
        if order_id in self._cancelling:
            return
        try:
            await self._rest.cancel(order_id)
        except ExchangeRejected as error:
            if error.code == "order_finished":
                return  # filled or cancelled already; its update is on its way
            if error.code == "order_not_found":
                self.open_orders.pop(order_id, None)
                self.unconfirmed.pop(order_id, None)
                return
            await self._reject(Cancel(order_id), error.code)
            return
        self._cancelling.add(order_id)

    async def _cancel_on_exit(self) -> None:
        """Best effort: cancel what the exchange says is open."""
        if self.instrument is None:
            return
        try:
            async with asyncio.timeout(EXIT_TIMEOUT):
                account = await self._rest.account_snapshot(
                    self.instrument.instrument_id
                )
                open_ids = [o.order_id for o in account.orders if o.is_open]
                for order_id in open_ids:
                    try:
                        await self._rest.cancel(order_id)
                    except ExchangeRejected:
                        pass
                if open_ids:
                    self.logger.info("cancelled %d open orders on exit", len(open_ids))
        except (ExchangeUnavailable, ExchangeRejected, TimeoutError) as error:
            self.logger.warning("could not cancel open orders on exit: %s", error)
