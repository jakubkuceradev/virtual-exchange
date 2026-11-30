/**
 * @implemented-ui Live exchange session: owns the public and private subscriptions,
 * recovery, and the participant-facing view of both.
 *
 * - Public socket (book, trades) runs regardless of credentials.
 * - A separate public news socket keeps feed recovery independent of trading
 *   readiness: a news gap never marks the market stale.
 * - Private socket (orders, fills) runs only for a token with read access.
 * - Every connection attempt is a Link; async continuations check `link.alive`,
 *   so late replies/events from an old token, account, or process are dropped.
 * - Recovery: subscribe first and buffer, fetch REST state, then apply buffered
 *   observations. Any stream break, missed heartbeat, or close resynchronizes
 *   with bounded backoff. A new process identity clears everything.
 * - The token lives only in this object's memory.
 */
import { isMultiple, isZero, normalizeInput } from '../trading/decimal.ts';
import type {
  AccountView,
  Identity,
  MarketView,
  NewsView,
  OrderInput,
  Outcome,
} from '../trading/types.ts';
import type { AccountSnapshot, AccountState } from './account.ts';
import {
  applyBalances,
  applyFills,
  applyOrders,
  balancesResponse,
  fillRows,
  holding,
  install,
  orderRows,
  snapshot,
} from './account.ts';
import { MarketHistory } from './history.ts';
import type { BookState } from './market.ts';
import { applyLevels, bookFromSnapshot, toBook } from './market.ts';
import type { Buffered, Feed } from './news.ts';
import { prepend, recover } from './news.ts';
import type { StreamEvent } from './protocol.ts';
import { Assembler, ProcessChanged } from './protocol.ts';
import type { Rest } from './rest.ts';
import { RestFailure } from './rest.ts';
import type { WireInstrument, WireOrder, WireTrade } from './wire.ts';
import {
  candleSnapshot,
  instrument as decodeInstrument,
  order as decodeOrder,
  trade as decodeTrade,
  list,
  object,
  text,
} from './wire.ts';

export type SocketLike = {
  onopen: (() => void) | null;
  onmessage: ((event: { data: unknown }) => void) | null;
  onclose: ((event: { code: number; reason: string }) => void) | null;
  onerror: (() => void) | null;
  send(data: string): void;
  close(code?: number, reason?: string): void;
};

export type Environment = {
  rest: Rest;
  /** Open a socket for one subscription; `channels` is informational. */
  openSocket: (channels: readonly string[]) => SocketLike;
  setTimeout: (callback: () => void, ms: number) => unknown;
  clearTimeout: (handle: unknown) => void;
  random: () => number;
  /** Wall clock, epoch milliseconds; ages the price history window. */
  now: () => number;
  /**
   * Run `callback` before the next render (browser: requestAnimationFrame, which
   * hidden tabs defer). State changes in between publish one view.
   */
  schedule: (callback: () => void) => void;
  randomBytes: (bytes: Uint8Array<ArrayBuffer>) => Uint8Array<ArrayBuffer>;
};

/** Heartbeats arrive every 10 s; allow 2.5 intervals before resynchronizing. */
export const HEARTBEAT_DEADLINE_MS = 25_000;
const BACKOFF_BASE_MS = 500;
const BACKOFF_CAP_MS = 15_000;
/** Trades fetched to bridge the candle snapshot to the stream. */
export const BRIDGE_PAGE_LIMIT = 3;
const BRIDGE_PAGE_SIZE = 200;

export type CommandState = {
  busy: boolean;
  /** Message for a submission whose outcome is unknown; blocks new submissions. */
  unresolved: string | null;
  /** True once a resync and lookup have both failed to find the unresolved order. */
  canDismiss: boolean;
  feedback: Outcome | null;
};

const IDLE: CommandState = {
  busy: false,
  unresolved: null,
  canDismiss: false,
  feedback: null,
};
/**
 * The account snapshot lists every order the account ever placed until the
 * exchange bounds it, so it gets longer than the default request timeout.
 */
const SNAPSHOT_TIMEOUT_MS = 30_000;
/** Lookups after an ambiguous submit: 1 s, 2 s, 4 s, 8 s, 16 s. */
const LOOKUP_ATTEMPTS = 5;

/** Canonical lowercase UUIDv4 from getRandomValues (works outside secure contexts). */
export function uuidV4(
  random: (bytes: Uint8Array<ArrayBuffer>) => Uint8Array<ArrayBuffer>,
) {
  const bytes = random(new Uint8Array(16));
  bytes[6] = ((bytes[6] ?? 0) & 0x0f) | 0x40;
  bytes[8] = ((bytes[8] ?? 0) & 0x3f) | 0x80;
  const hex = [...bytes].map((byte) => byte.toString(16).padStart(2, '0'));
  return `${hex.slice(0, 4).join('')}-${hex.slice(4, 6).join('')}-${hex.slice(6, 8).join('')}-${hex.slice(8, 10).join('')}-${hex.slice(10).join('')}`;
}

const STATUS_TEXT: Record<WireOrder['status'], string> = {
  open: 'is open',
  partially_filled: 'is partly filled and still open',
  filled: 'is filled',
  cancelled: 'is cancelled',
};

export type LiveView = {
  identity: Identity | null;
  market: MarketView;
  news: NewsView;
  account: AccountView;
  notice: string | null;
  commands: CommandState;
};

type AccountPhase =
  | 'signed-out'
  | 'connecting'
  | 'syncing'
  | 'ready'
  | 'stale'
  | 'rejected'
  | 'no-read'
  | 'not-provisioned';

/** Reuse the last value while its inputs are identical. */
class Memo<T> {
  private inputs: readonly unknown[] | null = null;
  private value: T | undefined;
  get(inputs: readonly unknown[], build: () => T): T {
    if (
      this.inputs === null ||
      this.inputs.length !== inputs.length ||
      this.inputs.some((input, index) => !Object.is(input, inputs[index]))
    ) {
      this.inputs = inputs;
      this.value = build();
    }
    return this.value as T;
  }
}

class Link {
  alive = true;
  socket: SocketLike | null = null;
  watchdog: unknown = null;
  /** Candle snapshot requested when the link starts; settles once installed. */
  candles: Promise<void> | null = null;
}

const initials = (name: string) =>
  name
    .split(/[^A-Za-z0-9]+/)
    .filter(Boolean)
    .map((part) => part.charAt(0))
    .slice(0, 2)
    .join('')
    .toUpperCase() || name.slice(0, 2).toUpperCase();

export class LiveSession {
  private readonly listeners = new Set<() => void>();
  private view: LiveView;
  private running = false;
  private publishPending = false;
  private readonly memo = {
    market: new Memo<MarketView>(),
    book: new Memo<MarketView['book']>(),
    instrument: new Memo<MarketView['instrument']>(),
    instruments: new Memo<MarketView['instruments']>(),
    identity: new Memo<Identity | null>(),
    news: new Memo<NewsView>(),
    account: new Memo<AccountView>(),
  };

  private processId: string | null = null;
  /** Every listed instrument; null until /instruments answered. */
  private instruments: WireInstrument[] | null = null;
  /** The selected instrument: the public market and account rows follow it. */
  private instrument: WireInstrument | null = null;
  /** The chosen instrument ID, kept across exchange restarts. */
  private selectedId: string | null = null;
  private restartedAt: number | null = null;

  // Public market
  private publicLink: Link | null = null;
  private publicAttempt = 0;
  private publicRetry: unknown = null;
  private marketPhase: MarketView['status'] = 'connecting';
  private book: BookState | null = null;
  private bookLive = false;
  /** Price history: separate from market readiness, never blocks trading. */
  private history = new MarketHistory();
  private historyPhase: MarketView['historyStatus'] = 'loading';
  private historySynced = false;
  private bufferedTrades: WireTrade[] = [];
  /** Local clock minus exchange clock, from the latest live trade. */
  private clockSkew = 0;

  // Public news
  private newsLink: Link | null = null;
  private newsAttempt = 0;
  private newsRetry: unknown = null;
  private newsPhase: NewsView['status'] = 'connecting';
  private feed: Feed = [];
  private newsSynced = false;
  private bufferedNews: Buffered[] = [];

  // Private account
  private token: string | null = null;
  private privateLink: Link | null = null;
  private privateAttempt = 0;
  private privateRetry: unknown = null;
  private accountPhase: AccountPhase = 'signed-out';
  private accountId: string | null = null;
  private permissions: readonly string[] = [];
  private account: AccountState | null = null;
  /** Fill history loads after the account is ready; trading never waits for it. */
  private fillsReady = false;
  private bufferedPrivate: StreamEvent[] = [];
  private balancesInFlight = false;
  private balancesQueued = false;

  private commands: CommandState = IDLE;
  /** Bumped whenever the account/process changes; stale command replies are dropped. */
  private epoch = 0;
  private pending: {
    clientOrderId: string;
    epoch: number;
    attempts: number;
    timer: unknown;
    resyncedSince: boolean;
  } | null = null;

  private readonly env: Environment;

  constructor(env: Environment) {
    this.env = env;
    this.view = this.compose();
  }

  // ---- Observation API (useSyncExternalStore) ----

  subscribe = (listener: () => void) => {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  };
  getView = () => this.view;

  /** Mark the view changed; one publish follows per scheduled frame. */
  private emit() {
    if (this.publishPending) return;
    this.publishPending = true;
    this.env.schedule(() => {
      this.publishPending = false;
      const next = this.compose();
      if (next === this.view) return;
      this.view = next;
      for (const listener of this.listeners) listener();
    });
  }

  // ---- Lifecycle ----

  start() {
    if (this.running) return;
    this.running = true;
    this.startPublic();
    this.startNews();
    if (this.token) this.startPrivate();
  }

  /** Close sockets and timers (navigation/unmount). Credentials stay in memory. */
  stop() {
    this.running = false;
    this.endPublic();
    this.endNews();
    this.endPrivate();
    this.env.clearTimeout(this.publicRetry);
    this.env.clearTimeout(this.newsRetry);
    this.env.clearTimeout(this.privateRetry);
  }

  async connect(token: string) {
    this.disconnect();
    this.epoch++;
    this.token = token;
    this.accountPhase = 'connecting';
    this.emit();
    if (this.running) await this.startPrivate();
  }

  disconnect() {
    this.endPrivate();
    this.env.clearTimeout(this.privateRetry);
    this.token = null;
    this.accountId = null;
    this.permissions = [];
    this.account = null;
    this.fillsReady = false;
    this.accountPhase = 'signed-out';
    this.privateAttempt = 0;
    this.epoch++;
    this.clearPending();
    this.commands = IDLE;
    this.emit();
  }

  // ---- Shared helpers ----

  private backoff(attempt: number) {
    const ceiling = Math.min(BACKOFF_CAP_MS, BACKOFF_BASE_MS * 2 ** attempt);
    return ceiling / 2 + (this.env.random() * ceiling) / 2;
  }

  private open(
    link: Link,
    channels: string[],
    token: string | null,
    handle: (event: StreamEvent) => void,
    closed: (code: number, reason: string) => void,
  ) {
    const assembler = new Assembler(channels, this.processId);
    const socket = this.env.openSocket(channels);
    link.socket = socket;
    const arm = () => {
      this.env.clearTimeout(link.watchdog);
      link.watchdog = this.env.setTimeout(() => {
        if (link.alive) closed(0, 'heartbeat_missed');
      }, HEARTBEAT_DEADLINE_MS);
    };
    socket.onopen = () => {
      if (!link.alive) return;
      arm();
      socket.send(
        JSON.stringify(
          token
            ? { type: 'subscribe', channels, token }
            : { type: 'subscribe', channels },
        ),
      );
    };
    socket.onmessage = (event) => {
      if (!link.alive) return;
      arm();
      try {
        if (typeof event.data !== 'string') throw new Error('Binary frame');
        for (const item of assembler.feed(event.data)) handle(item);
      } catch (error) {
        if (error instanceof ProcessChanged) this.processChanged();
        else if (link.alive) closed(0, 'stream_broken');
      }
    };
    socket.onclose = (event) => {
      if (link.alive) closed(event.code, event.reason);
    };
    socket.onerror = () => {};
  }

  private kill(link: Link | null) {
    if (!link) return;
    link.alive = false;
    this.env.clearTimeout(link.watchdog);
    try {
      link.socket?.close(1000);
    } catch {
      // Already closed.
    }
  }

  /** Reject REST data from another process: the exchange restarted. */
  private sameProcess(processId: string) {
    if (this.processId === null) this.processId = processId;
    if (processId === this.processId) return true;
    this.processChanged();
    return false;
  }

  private processChanged() {
    const restarted = this.processId !== null;
    this.endPublic();
    this.endNews();
    this.endPrivate();
    this.processId = null;
    this.instruments = null;
    this.instrument = null;
    this.book = null;
    this.bookLive = false;
    this.history = new MarketHistory();
    this.historySynced = false;
    this.historyPhase = 'loading';
    this.feed = [];
    this.newsSynced = false;
    this.newsPhase = 'connecting';
    this.account = null;
    this.fillsReady = false;
    if (restarted) this.restartedAt = Date.now();
    this.epoch++;
    this.clearPending();
    this.commands = {
      ...IDLE,
      feedback: this.commands.unresolved
        ? {
            kind: 'info',
            message:
              'The exchange restarted before the unresolved order was confirmed. Nothing was resubmitted; your orders and fills show what the exchange committed.',
          }
        : this.commands.feedback,
    };
    this.marketPhase = 'connecting';
    if (this.accountPhase === 'ready' || this.accountPhase === 'syncing')
      this.accountPhase = 'connecting';
    this.emit();
    if (!this.running) return;
    this.publicAttempt = 0;
    this.newsAttempt = 0;
    this.privateAttempt = 0;
    this.startPublic();
    this.startNews();
    if (this.token) void this.startPrivate();
  }

  // ---- Public market ----

  private endPublic() {
    this.kill(this.publicLink);
    this.publicLink = null;
  }

  private retryPublic() {
    this.endPublic();
    this.bookLive = false;
    this.historySynced = false;
    if (this.historyPhase === 'ready') this.historyPhase = 'stale';
    this.marketPhase = this.book ? 'stale' : 'unavailable';
    this.emit();
    if (!this.running) return;
    this.env.clearTimeout(this.publicRetry);
    this.publicRetry = this.env.setTimeout(
      () => this.startPublic(),
      this.backoff(this.publicAttempt++),
    );
  }

  /**
   * The selected instrument's candle snapshot and subscription start
   * together, so the chart needs one round trip once instruments are known.
   */
  private startPublic() {
    this.endPublic();
    const link = new Link();
    this.publicLink = link;
    this.bufferedTrades = [];
    const instrument = this.instrument;
    if (!instrument) {
      void this.loadInstruments(link);
      return;
    }
    const id = instrument.instrumentId;
    this.open(
      link,
      [`book:${id}`, `trades:${id}`],
      null,
      (event) => this.onPublic(link, event),
      () => this.retryPublic(),
    );
    link.candles = this.loadCandles(link, id);
  }

  /** List instruments, select one (the chosen, else the first), then start. */
  private async loadInstruments(link: Link) {
    try {
      const raw = object(
        await this.env.rest.get('/instruments'),
        'instruments',
      );
      if (!link.alive || !this.sameProcess(text(raw.process_id))) return;
      const instruments = list(raw.data).map(decodeInstrument);
      const selected =
        instruments.find((i) => i.instrumentId === this.selectedId) ??
        instruments[0];
      if (!selected) throw new Error('No instrument');
      this.instruments = instruments;
      this.instrument = selected;
      this.emit();
      this.startPublic();
    } catch {
      if (link.alive) this.retryPublic();
    }
  }

  /** Show another instrument's market; the account stream is unaffected. */
  selectInstrument = (instrumentId: string) => {
    const next = this.instruments?.find((i) => i.instrumentId === instrumentId);
    if (!next || next === this.instrument) return;
    this.selectedId = instrumentId;
    this.instrument = next;
    this.book = null;
    this.bookLive = false;
    this.history = new MarketHistory();
    this.historySynced = false;
    this.historyPhase = 'loading';
    this.marketPhase = 'connecting';
    if (
      !this.commands.busy &&
      !this.commands.unresolved &&
      this.commands.feedback
    ) {
      this.commands = { ...this.commands, feedback: null };
    }
    this.emit();
    if (!this.running) return;
    this.env.clearTimeout(this.publicRetry);
    this.publicAttempt = 0;
    this.startPublic();
  };

  /**
   * Replace the price history with a fresh candle snapshot, retrying with
   * backoff. Runs only while live trades are buffered (not yet synced), so the
   * snapshot plus the bridge and buffer reproduce every execution exactly once.
   */
  private async loadCandles(link: Link, instrumentId: string) {
    for (let attempt = 0; link.alive; attempt++) {
      try {
        const snapshot = candleSnapshot(
          await this.env.rest.get(
            `/candles?instrument_id=${encodeURIComponent(instrumentId)}`,
          ),
        );
        if (!link.alive || !this.sameProcess(snapshot.processId)) return;
        this.history = MarketHistory.fromCandles(
          snapshot.candles,
          snapshot.throughTradeId,
        );
        this.historyPhase = 'ready';
        this.emit();
        return;
      } catch {
        if (!link.alive) return;
        if (this.historyPhase !== 'stale') this.historyPhase = 'unavailable';
        this.emit();
      }
      await new Promise<void>((resolve) => {
        this.env.setTimeout(() => resolve(), this.backoff(attempt));
      });
    }
  }

  private onPublic(link: Link, event: StreamEvent) {
    switch (event.kind) {
      case 'subscribed':
        void this.syncHistory(link);
        return;
      case 'snapshot':
        this.book = bookFromSnapshot(event.payload);
        this.bookLive = true;
        break;
      case 'update':
        if (event.channel.startsWith('book:')) {
          if (!this.book || !this.bookLive)
            throw new Error('Update before snapshot');
          this.book = applyLevels(this.book, event.payload);
        } else {
          const trades = list(event.payload, 'trades').map(decodeTrade);
          const newest = trades.at(-1);
          if (newest) this.clockSkew = this.env.now() - newest.executedAt;
          if (!this.historySynced) {
            this.bufferedTrades.push(...trades);
            return;
          }
          let changed = false;
          for (const entry of trades)
            changed = this.history.add(entry) || changed;
          if (!changed) return;
        }
        break;
      case 'heartbeat':
        return;
    }
    this.marketReady();
    this.emit();
  }

  /**
   * After the subscription is confirmed, bridge the candle snapshot to the
   * stream with the few trades executed in between (newest first, stopping at
   * the snapshot's last trade), then apply buffered live trades.
   */
  private async syncHistory(link: Link) {
    await link.candles;
    if (!link.alive || !this.instrument) return;
    const instrumentId = this.instrument.instrumentId;
    const bridged: WireTrade[] = [];
    let reached = false;
    let cursor: string | null = null;
    for (let pages = 0, attempt = 0; pages < BRIDGE_PAGE_LIMIT; ) {
      let page: Awaited<ReturnType<Rest['page']>>;
      let trades: WireTrade[];
      try {
        page = await this.env.rest.page('/trades', null, {
          instrument_id: instrumentId,
          limit: String(BRIDGE_PAGE_SIZE),
          ...(cursor ? { cursor } : {}),
        });
        trades = page.data.map(decodeTrade);
      } catch {
        if (!link.alive) return;
        await new Promise<void>((resolve) => {
          this.env.setTimeout(() => resolve(), this.backoff(attempt++));
        });
        if (!link.alive) return;
        continue;
      }
      if (!link.alive || !this.sameProcess(page.processId)) return;
      pages++;
      bridged.push(...trades);
      const oldest = trades.at(-1);
      if (!oldest || !page.nextCursor || this.history.has(oldest)) {
        reached = true;
        break;
      }
      cursor = page.nextCursor;
    }
    // Too many trades in between: a snapshot taken now, while subscribed and
    // buffering, leaves no gap.
    if (!reached) {
      await this.loadCandles(link, instrumentId);
      if (!link.alive) return;
    } else this.history.load(bridged);
    for (const entry of this.bufferedTrades) this.history.add(entry);
    this.bufferedTrades = [];
    this.historySynced = true;
    this.historyPhase = 'ready';
    this.emit();
  }

  private marketReady() {
    if (this.bookLive && this.instrument) {
      this.marketPhase = 'ready';
      this.publicAttempt = 0;
    }
  }

  // ---- Public news ----

  private endNews() {
    this.kill(this.newsLink);
    this.newsLink = null;
  }

  private retryNews() {
    this.endNews();
    this.newsSynced = false;
    this.newsPhase =
      this.newsPhase === 'ready' || this.newsPhase === 'stale'
        ? 'stale'
        : 'unavailable';
    this.emit();
    if (!this.running) return;
    this.env.clearTimeout(this.newsRetry);
    this.newsRetry = this.env.setTimeout(
      () => this.startNews(),
      this.backoff(this.newsAttempt++),
    );
  }

  private startNews() {
    this.endNews();
    const link = new Link();
    this.newsLink = link;
    this.bufferedNews = [];
    this.open(
      link,
      ['news'],
      null,
      (event) => this.onNews(link, event),
      () => this.retryNews(),
    );
  }

  private onNews(link: Link, event: StreamEvent) {
    if (event.kind === 'subscribed') {
      void this.syncNews(link, event.baselines.news ?? 0);
    } else if (event.kind === 'update') {
      if (!this.newsSynced) {
        this.bufferedNews.push({
          sequence: event.sequence,
          payload: event.payload,
        });
        return;
      }
      this.feed = prepend(this.feed, event.payload);
      this.emit();
    }
  }

  /** Page the list at the subscription baseline, then apply newer buffered items. */
  private async syncNews(link: Link, baseline: number) {
    try {
      const page = await this.env.rest.all('/news', null, {
        high_watermark: String(baseline),
      });
      if (!link.alive || !this.sameProcess(page.processId)) return;
      this.feed = recover(page.data, baseline, this.bufferedNews);
      this.bufferedNews = [];
      this.newsSynced = true;
      this.newsPhase = 'ready';
      this.newsAttempt = 0;
      this.emit();
    } catch {
      if (link.alive) this.retryNews();
    }
  }

  // ---- Private account ----

  private endPrivate() {
    this.kill(this.privateLink);
    this.privateLink = null;
  }

  private stopPrivate(phase: AccountPhase) {
    this.endPrivate();
    this.env.clearTimeout(this.privateRetry);
    this.accountPhase = phase;
    if (phase === 'rejected') {
      this.token = null;
      this.accountId = null;
      this.permissions = [];
    }
    this.account = null;
    this.fillsReady = false;
    this.emit();
  }

  private retryPrivate() {
    this.endPrivate();
    if (this.account) this.accountPhase = 'stale';
    else this.accountPhase = 'connecting';
    this.emit();
    if (!this.running || !this.token) return;
    this.env.clearTimeout(this.privateRetry);
    this.privateRetry = this.env.setTimeout(
      () => void this.startPrivate(),
      this.backoff(this.privateAttempt++),
    );
  }

  private async startPrivate() {
    this.endPrivate();
    const token = this.token;
    if (!token) return;
    const link = new Link();
    this.privateLink = link;
    this.bufferedPrivate = [];
    try {
      const raw = object(
        await this.env.rest.get('/identity', token),
        'identity',
      );
      if (!link.alive) return;
      this.accountId = text(raw.account_id);
      this.permissions = list(raw.permissions).map((value) => text(value));
    } catch (error) {
      if (!link.alive) return;
      if (error instanceof RestFailure && error.kind === 'unauthenticated')
        this.stopPrivate('rejected');
      else this.retryPrivate();
      return;
    }
    if (!this.permissions.includes('read')) {
      this.stopPrivate('no-read');
      return;
    }
    if (this.accountPhase !== 'stale') this.accountPhase = 'connecting';
    this.emit();
    this.open(
      link,
      ['orders', 'fills'],
      token,
      (event) => this.onPrivate(link, token, event),
      (code, reason) => {
        if (code === 4401) this.stopPrivate('rejected');
        else if (code === 4403)
          this.stopPrivate(
            reason === 'account_not_provisioned'
              ? 'not-provisioned'
              : 'no-read',
          );
        else this.retryPrivate();
      },
    );
  }

  private onPrivate(link: Link, token: string, event: StreamEvent) {
    if (event.kind === 'subscribed') {
      void this.syncAccount(link, token);
      return;
    }
    if (event.kind !== 'update') return;
    if (this.accountPhase !== 'ready' || !this.account) {
      this.bufferedPrivate.push(event);
      return;
    }
    this.account = this.applyPrivate(this.account, event);
    this.matchPending();
    this.emit();
    void this.refreshBalances(link, token);
  }

  private applyPrivate(state: AccountState, event: StreamEvent): AccountState {
    if (event.kind !== 'update') return state;
    return event.channel === 'orders'
      ? applyOrders(state, event.payload)
      : applyFills(state, event.payload);
  }

  private async syncAccount(link: Link, token: string) {
    this.accountPhase = this.account ? 'stale' : 'syncing';
    let base: AccountSnapshot;
    try {
      base = snapshot(
        await this.env.rest.get(
          '/account/snapshot',
          token,
          SNAPSHOT_TIMEOUT_MS,
        ),
      );
      if (!link.alive || !this.sameProcess(base.processId)) return;
    } catch (error) {
      if (!link.alive) return;
      if (error instanceof RestFailure && error.kind === 'unauthenticated')
        this.stopPrivate('rejected');
      else if (error instanceof RestFailure && error.kind === 'forbidden')
        this.stopPrivate(
          error.code === 'account_not_provisioned'
            ? 'not-provisioned'
            : 'no-read',
        );
      else this.retryPrivate();
      return;
    }
    // Fills observed before this resync stay; the fill load and buffered
    // events merge into them by fill ID.
    if (!this.account) this.fillsReady = false;
    let state = install(base, this.account?.fills);
    const newer = this.bufferedPrivate.some(
      (event) => event.kind === 'update' && event.commitId > base.commitId,
    );
    for (const event of this.bufferedPrivate)
      state = this.applyPrivate(state, event);
    this.bufferedPrivate = [];
    this.account = state;
    this.accountPhase = 'ready';
    this.privateAttempt = 0;
    if (this.pending) this.pending.resyncedSince = true;
    this.matchPending();
    this.emit();
    if (newer) void this.refreshBalances(link, token);
    void this.loadFills(link, token, base.fillHighWatermark);
  }

  /** Fill history up to the snapshot's watermark, retried until it loads. */
  private async loadFills(link: Link, token: string, watermark: number) {
    for (let attempt = 0; link.alive; attempt++) {
      try {
        const page = await this.env.rest.all('/fills', token, {
          high_watermark: String(watermark),
        });
        if (!link.alive || !this.account || !this.sameProcess(page.processId))
          return;
        this.account = applyFills(this.account, page.data);
        this.fillsReady = true;
        this.emit();
        return;
      } catch (error) {
        if (!link.alive) return;
        if (error instanceof RestFailure && error.kind === 'unauthenticated') {
          this.stopPrivate('rejected');
          return;
        }
      }
      await new Promise<void>((resolve) => {
        this.env.setTimeout(() => resolve(), this.backoff(attempt));
      });
    }
  }

  /** Coalesced: one request in flight, at most one queued behind it. */
  private async refreshBalances(link: Link, token: string) {
    if (this.balancesInFlight) {
      this.balancesQueued = true;
      return;
    }
    this.balancesInFlight = true;
    try {
      const reply = balancesResponse(
        await this.env.rest.get('/balances', token),
      );
      if (link.alive && this.account && this.sameProcess(reply.processId)) {
        this.account = applyBalances(this.account, reply.balances);
        this.emit();
      }
    } catch {
      // A later observation or resync refreshes balances again.
    } finally {
      this.balancesInFlight = false;
      if (this.balancesQueued && link.alive) {
        this.balancesQueued = false;
        void this.refreshBalances(link, token);
      }
    }
  }

  // ---- Commands ----

  clearFeedback = () => {
    if (!this.commands.feedback) return;
    this.commands = { ...this.commands, feedback: null };
    this.emit();
  };

  private setCommands(next: Partial<CommandState>) {
    this.commands = { ...this.commands, ...next };
    this.emit();
  }

  /** Why a command cannot be sent now, or null. */
  private refusal(): string | null {
    if (this.commands.busy) return 'Wait for the previous action to finish.';
    if (this.accountPhase !== 'ready' || !this.account)
      return 'Your account is not up to date yet.';
    if (!this.permissions.includes('trade')) return 'This token is read-only.';
    if (this.marketPhase !== 'ready')
      return 'The market is not up to date yet.';
    return null;
  }

  private validate(input: OrderInput): Outcome | null {
    const instrument = this.instrument;
    if (!instrument)
      return { kind: 'rejected', message: 'The market is not loaded yet.' };
    const price = normalizeInput(input.price);
    if (
      !price ||
      isZero(price) ||
      !isMultiple(price, instrument.priceIncrement)
    )
      return {
        kind: 'rejected',
        field: 'price',
        message: `Enter a positive price in steps of ${instrument.priceIncrement} ${instrument.quoteAsset}.`,
      };
    const quantity = normalizeInput(input.quantity);
    if (
      !quantity ||
      isZero(quantity) ||
      !isMultiple(quantity, instrument.quantityIncrement)
    )
      return {
        kind: 'rejected',
        field: 'quantity',
        message: `Enter a positive quantity in steps of ${instrument.quantityIncrement} ${instrument.baseAsset}.`,
      };
    return null;
  }

  submit = async (input: OrderInput): Promise<Outcome> => {
    const refused = this.commands.unresolved ?? this.refusal();
    if (refused) return { kind: 'rejected', message: refused };
    const invalid = this.validate(input);
    if (invalid) {
      this.setCommands({ feedback: invalid });
      return invalid;
    }
    const instrument = this.instrument as WireInstrument;
    const token = this.token as string;
    const epoch = this.epoch;
    // One client ID per deliberate action, retained for reconciliation.
    const clientOrderId = uuidV4(this.env.randomBytes);
    const body = {
      instrument_id: instrument.instrumentId,
      side: input.side,
      price: normalizeInput(input.price),
      quantity: normalizeInput(input.quantity),
      client_order_id: clientOrderId,
      type: 'limit',
    };
    this.setCommands({ busy: true, feedback: null });
    let outcome: Outcome;
    try {
      const receipt = object(await this.env.rest.post('/orders', body, token));
      if (epoch !== this.epoch) return this.superseded();
      outcome = {
        kind: 'accepted',
        message: `Order ${text(receipt.order_id).slice(0, 8)} accepted. Its status below updates as the exchange matches it.`,
      };
    } catch (error) {
      if (epoch !== this.epoch) return this.superseded();
      outcome = this.submitFailure(error, instrument, clientOrderId);
    }
    this.setCommands({ busy: false, feedback: outcome });
    this.refreshAfterCommand();
    return outcome;
  };

  private superseded(): Outcome {
    return {
      kind: 'info',
      message: 'The connection changed before the exchange replied.',
    };
  }

  private submitFailure(
    error: unknown,
    instrument: WireInstrument,
    clientOrderId: string,
  ): Outcome {
    if (!(error instanceof RestFailure)) return this.unresolve(clientOrderId);
    switch (error.kind) {
      case 'conflict':
        if (error.code === 'insufficient_funds')
          return {
            kind: 'rejected',
            field: 'quantity',
            message: `Not enough available funds: buys reserve price × quantity in ${instrument.quoteAsset}; sells reserve ${instrument.baseAsset}. Open orders keep their reservations.`,
          };
        // A duplicate of a fresh ID means an earlier attempt may have landed.
        return this.unresolve(clientOrderId);
      case 'invalid':
        return {
          kind: 'rejected',
          message:
            'The exchange rejected the order. Check that price and quantity match the market increments.',
        };
      case 'unauthenticated':
        this.stopPrivate('rejected');
        return {
          kind: 'rejected',
          message: 'Your token is no longer accepted.',
        };
      case 'forbidden':
        return {
          kind: 'rejected',
          message:
            error.code === 'account_not_provisioned'
              ? 'This account has no trading allocation.'
              : 'This token cannot place orders.',
        };
      case 'unavailable':
        return {
          kind: 'rejected',
          message:
            'The exchange is not accepting orders right now. Nothing was submitted.',
        };
      default:
        return this.unresolve(clientOrderId);
    }
  }

  /** The submit may or may not have committed: look it up, never resubmit. */
  private unresolve(clientOrderId: string): Outcome {
    this.clearPending();
    this.pending = {
      clientOrderId,
      epoch: this.epoch,
      attempts: 0,
      timer: null,
      resyncedSince: false,
    };
    const message =
      'The exchange did not confirm your order. Checking whether it was received — it will not be sent again automatically.';
    this.commands = {
      ...this.commands,
      unresolved: message,
      canDismiss: false,
    };
    void this.lookup();
    return { kind: 'unresolved', message };
  }

  private clearPending() {
    if (this.pending) this.env.clearTimeout(this.pending.timer);
    this.pending = null;
  }

  private resolvePending(order: WireOrder) {
    this.clearPending();
    this.setCommands({
      unresolved: null,
      canDismiss: false,
      feedback: {
        kind: 'accepted',
        message: `The exchange received your order ${order.orderId.slice(0, 8)}; it ${STATUS_TEXT[order.status]}.`,
      },
    });
  }

  private matchPending() {
    const pending = this.pending;
    if (!pending || !this.account) return;
    for (const order of this.account.orders.values())
      if (order.clientOrderId === pending.clientOrderId) {
        this.resolvePending(order);
        return;
      }
  }

  private async lookup() {
    const pending = this.pending;
    const token = this.token;
    if (!pending || !token) return;
    pending.attempts++;
    try {
      const raw = object(
        await this.env.rest.get(
          `/orders/client:${pending.clientOrderId}`,
          token,
        ),
      );
      if (this.pending !== pending || pending.epoch !== this.epoch) return;
      if (!this.sameProcess(text(raw.process_id))) return;
      this.resolvePending(decodeOrder(raw.data));
      return;
    } catch (error) {
      if (this.pending !== pending) return;
      const missing =
        error instanceof RestFailure && error.kind === 'not_found';
      // Not found proves nothing on its own; allow dismissal only after a full
      // private resync completed since the ambiguous submit also missed it.
      if (missing && pending.resyncedSince && !this.commands.canDismiss)
        this.setCommands({
          canDismiss: true,
          unresolved:
            'Your order was not found after refreshing your account. If it reaches the exchange later it will appear under Your orders. You can dismiss this to continue.',
        });
    }
    if (pending.attempts < LOOKUP_ATTEMPTS)
      pending.timer = this.env.setTimeout(
        () => void this.lookup(),
        1000 * 2 ** (pending.attempts - 1),
      );
  }

  /** Re-check an unresolved order: full private resync, then a lookup. */
  checkUnresolved = () => {
    const pending = this.pending;
    if (!pending) return;
    pending.attempts = 0;
    pending.resyncedSince = false;
    this.env.clearTimeout(pending.timer);
    void this.startPrivate();
    pending.timer = this.env.setTimeout(() => void this.lookup(), 1000);
  };

  dismissUnresolved = () => {
    if (!this.commands.canDismiss) return;
    this.clearPending();
    this.setCommands({ unresolved: null, canDismiss: false });
  };

  cancel = async (orderId: string): Promise<Outcome> => {
    const refused = this.refusal();
    if (refused) return { kind: 'rejected', message: refused };
    const token = this.token as string;
    const epoch = this.epoch;
    const label = orderId.slice(0, 8);
    this.setCommands({ busy: true, feedback: null });
    let outcome: Outcome;
    try {
      await this.env.rest.delete(
        `/orders/${encodeURIComponent(orderId)}`,
        token,
      );
      if (epoch !== this.epoch) return this.superseded();
      outcome = {
        kind: 'accepted',
        message: `Order ${label} cancelled. Its reservation is released.`,
      };
    } catch (error) {
      if (epoch !== this.epoch) return this.superseded();
      outcome = await this.cancelFailure(error, orderId, token, epoch);
    }
    this.setCommands({ busy: false, feedback: outcome });
    this.refreshAfterCommand();
    return outcome;
  };

  /** A lost race or unknown result: show the order's actual state. */
  private async cancelFailure(
    error: unknown,
    orderId: string,
    token: string,
    epoch: number,
  ): Promise<Outcome> {
    const label = orderId.slice(0, 8);
    if (error instanceof RestFailure && error.kind === 'not_found')
      return { kind: 'rejected', message: `Order ${label} was not found.` };
    if (error instanceof RestFailure && error.kind === 'unauthenticated') {
      this.stopPrivate('rejected');
      return { kind: 'rejected', message: 'Your token is no longer accepted.' };
    }
    try {
      const raw = object(
        await this.env.rest.get(
          `/orders/${encodeURIComponent(orderId)}`,
          token,
        ),
      );
      if (epoch !== this.epoch || !this.sameProcess(text(raw.process_id)))
        return this.superseded();
      const current = decodeOrder(raw.data);
      if (this.account) this.account = applyOrders(this.account, [raw.data]);
      const finished =
        current.status === 'filled' || current.status === 'cancelled';
      return finished
        ? {
            kind: 'info',
            message: `Order ${label} ${STATUS_TEXT[current.status]}; it finished before the cancellation took effect.`,
          }
        : {
            kind: 'rejected',
            message: `The cancellation of order ${label} was not confirmed; the order ${STATUS_TEXT[current.status]}. Try again.`,
          };
    } catch {
      return {
        kind: 'unresolved',
        message: `The cancellation of order ${label} was not confirmed. Its state will update when the connection recovers.`,
      };
    }
  }

  private refreshAfterCommand() {
    const link = this.privateLink;
    const token = this.token;
    if (link && token && this.account) void this.refreshBalances(link, token);
  }

  // ---- View composition ----

  private compose(): LiveView {
    const history = this.history;
    history.advance(this.env.now() - this.clockSkew);
    const instrument = this.memo.instrument.get([this.instrument], () =>
      this.instrument
        ? {
            id: this.instrument.instrumentId,
            baseAsset: this.instrument.baseAsset,
            quoteAsset: this.instrument.quoteAsset,
            baseName: null,
            priceIncrement: this.instrument.priceIncrement,
            quantityIncrement: this.instrument.quantityIncrement,
          }
        : null,
    );
    const instruments = this.memo.instruments.get([this.instruments], () =>
      (this.instruments ?? []).map((item) => ({
        id: item.instrumentId,
        baseAsset: item.baseAsset,
        quoteAsset: item.quoteAsset,
        baseName: null,
        priceIncrement: item.priceIncrement,
        quantityIncrement: item.quantityIncrement,
      })),
    );
    const book = this.memo.book.get([this.book], () =>
      this.book ? toBook(this.book) : null,
    );
    const market = this.memo.market.get(
      [
        this.marketPhase,
        instruments,
        instrument,
        book,
        history,
        history.version,
        this.historyPhase,
      ],
      (): MarketView => {
        return {
          status: this.marketPhase,
          instruments,
          instrument,
          book,
          lastPrice: history.lastPrice,
          chart: history.chart,
          stats: history.stats,
          historyStatus: this.historyPhase,
          statsLabel: '1H',
          historyNote: 'Last 60 minutes',
        };
      },
    );
    const identity = this.memo.identity.get(
      [this.accountId, this.permissions],
      (): Identity | null =>
        this.accountId
          ? {
              accountId: this.accountId,
              name: this.accountId,
              initials: initials(this.accountId),
              permissions: this.permissions,
            }
          : null,
    );
    const news = this.memo.news.get([this.newsPhase, this.feed], () => ({
      status: this.newsPhase,
      items: this.feed,
    }));
    const account = this.memo.account.get(
      [
        this.accountPhase,
        this.accountId,
        this.account,
        this.fillsReady,
        this.instrument,
        this.permissions,
      ],
      () => this.composeAccount(),
    );
    const notice = this.notice();
    const previous = this.view as LiveView | undefined;
    if (
      previous &&
      previous.market === market &&
      previous.identity === identity &&
      previous.news === news &&
      previous.account === account &&
      previous.notice === notice &&
      previous.commands === this.commands
    )
      return previous;
    return {
      identity,
      market,
      news,
      account,
      notice,
      commands: this.commands,
    };
  }

  private composeAccount(): AccountView {
    const phase = this.accountPhase;
    const accountId = this.accountId ?? '';
    if (phase === 'signed-out' || phase === 'rejected')
      return { status: phase };
    if (phase === 'no-read' || phase === 'not-provisioned')
      return { status: phase, accountId };
    if (!this.account || !this.instrument) return { status: 'connecting' };
    return this.ready(phase === 'ready' ? 'ready' : 'stale');
  }

  private ready(status: 'ready' | 'stale'): AccountView {
    const account = this.account as AccountState;
    const instrument = this.instrument as WireInstrument;
    return {
      status,
      accountId: this.accountId ?? '',
      canTrade: this.permissions.includes('trade'),
      cash: holding(account.balances, instrument.quoteAsset),
      asset: holding(account.balances, instrument.baseAsset),
      orders: orderRows(account, instrument.instrumentId),
      fills: fillRows(account, instrument.instrumentId),
      fillsReady: this.fillsReady,
    };
  }

  private notice(): string | null {
    const parts: string[] = [];
    if (this.restartedAt !== null)
      parts.push(
        `The exchange restarted at ${new Date(this.restartedAt).toLocaleTimeString('en-GB')}. Your account was restored from its last committed state.`,
      );
    if (this.marketPhase === 'unavailable')
      parts.push('The exchange is unreachable. Retrying…');
    else if (this.marketPhase === 'stale' || this.accountPhase === 'stale')
      parts.push('Connection to the exchange was interrupted. Reconnecting…');
    return parts.length ? parts.join(' ') : null;
  }
}
