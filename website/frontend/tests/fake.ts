/** Deterministic fakes for LiveSession: sockets, timers, and a controllable fetch. */
import { createRest } from '../src/live/rest.ts';
import type { Environment, SocketLike } from '../src/live/session.ts';
import { LiveSession } from '../src/live/session.ts';

export class FakeSocket implements SocketLike {
  onopen: (() => void) | null = null;
  onmessage: ((event: { data: unknown }) => void) | null = null;
  onclose: ((event: { code: number; reason: string }) => void) | null = null;
  onerror: (() => void) | null = null;
  sent: unknown[] = [];
  closed = false;
  send(data: string) {
    this.sent.push(JSON.parse(data));
  }
  close() {
    this.closed = true;
  }
  open() {
    this.onopen?.();
  }
  deliver(...frames: string[]) {
    for (const data of frames) this.onmessage?.({ data });
  }
  drop(code = 1006, reason = '') {
    this.closed = true;
    this.onclose?.({ code, reason });
  }
}

type Reply = { status: number; body: unknown };
type Pending = {
  path: string;
  auth: string | null;
  body: unknown;
  resolve: (reply: Reply) => void;
  reject: (error: Error) => void;
};

/** `frames: 'manual'` queues publishes until `frame()`; default publishes at once. */
export function harness(options: { frames?: 'sync' | 'manual' } = {}) {
  const frames: (() => void)[] = [];
  /** Market and account sockets; news sockets are kept apart in `newsSockets`. */
  const sockets: FakeSocket[] = [];
  const newsSockets: FakeSocket[] = [];
  const requests: Pending[] = [];
  let now = 0;
  const timers = new Map<number, { at: number; callback: () => void }>();
  let nextTimer = 1;
  let uuids = 0;
  const fetcher = (input: string, init?: RequestInit) =>
    new Promise<Response>((resolve, reject) => {
      const headers = (init?.headers ?? {}) as Record<string, string>;
      requests.push({
        path: input.replace(/^\/exchange/, ''),
        auth: headers.Authorization ?? null,
        body:
          typeof init?.body === 'string' ? JSON.parse(init.body) : undefined,
        resolve: ({ status, body }) =>
          resolve(new Response(JSON.stringify(body), { status })),
        reject,
      });
    });
  const env: Environment = {
    rest: createRest('/exchange', fetcher),
    openSocket: (channels) => {
      const socket = new FakeSocket();
      (channels.includes('news') ? newsSockets : sockets).push(socket);
      return socket;
    },
    setTimeout: (callback, ms) => {
      const id = nextTimer++;
      timers.set(id, { at: now + ms, callback });
      return id;
    },
    clearTimeout: (handle) => {
      timers.delete(handle as number);
    },
    random: () => 0.5,
    now: () => now,
    schedule: (callback) => {
      if (options.frames === 'manual') frames.push(callback);
      else callback();
    },
    randomBytes: (bytes) => {
      for (let i = 0; i < bytes.length; i++) bytes[i] = (i * 37 + uuids) & 0xff;
      uuids++;
      return bytes;
    },
  };
  const session = new LiveSession(env);
  const flush = async () => {
    for (let i = 0; i < 10; i++) await Promise.resolve();
    await new Promise((resolve) => setImmediate(resolve));
  };
  return {
    session,
    sockets,
    newsSockets,
    requests,
    flush,
    pendingTimers: () => timers.size,
    /** Run queued publishes (manual frames). */
    frame() {
      for (const callback of frames.splice(0)) callback();
    },
    /** Answer the oldest pending request for `path` (prefix match). */
    async reply(path: string, body: unknown, status = 200) {
      await flush();
      const index = requests.findIndex((request) =>
        request.path.startsWith(path),
      );
      if (index < 0)
        throw new Error(
          `No pending request for ${path}: ${requests.map((r) => r.path).join(', ')}`,
        );
      const [request] = requests.splice(index, 1);
      request?.resolve({ status, body });
      await flush();
      return request as Pending;
    },
    async fail(path: string) {
      await flush();
      const index = requests.findIndex((request) =>
        request.path.startsWith(path),
      );
      const [request] = requests.splice(index, 1);
      request?.reject(new TypeError('network'));
      await flush();
    },
    async advance(ms: number) {
      now += ms;
      for (const [id, timer] of [...timers].sort((a, b) => a[1].at - b[1].at))
        if (timer.at <= now) {
          timers.delete(id);
          timer.callback();
        }
      await flush();
    },
  };
}

const QC = {
  instrument_id: 'QC-EUR',
  base_asset: 'QC',
  quote_asset: 'EUR',
  price_increment: '0.01',
  quantity_increment: '0.1',
};
const QCX = {
  instrument_id: 'QCX-EUR',
  base_asset: 'QCX',
  quote_asset: 'EUR',
  price_increment: '0.1',
  quantity_increment: '0.001',
};
/** GET /instruments reply; `both` lists a second instrument, QCX-EUR. */
export const instruments = (process = 'process-1', both = false) => ({
  process_id: process,
  data: both ? [QC, QCX] : [QC],
});
export const page = (data: unknown[], process = 'process-1') => ({
  process_id: process,
  commit_id: 0,
  data,
  next_cursor: null,
  high_watermark: data.length,
});

/** GET /candles reply: buckets plus the last trade they include. */
export const candles = (
  data: unknown[] = [],
  through: string | null = null,
  process = 'process-1',
) => ({
  process_id: process,
  commit_id: 1,
  granularity: 60,
  through_trade_id: through,
  data,
});
export const candleRecord = (
  start: string,
  open: string,
  high: string,
  low: string,
  close: string,
  volume: string,
) => ({ start, open, high, low, close, volume });
