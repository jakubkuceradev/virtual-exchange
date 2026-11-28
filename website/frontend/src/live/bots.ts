/**
 * @implemented-ui The caller's bots from the website backend (proxied under /website).
 * Polls GET /bots with the in-memory token: every 2 s while a bot is starting
 * or stopping, otherwise every 15 s, and at once after each command. The
 * backend records a start or stop before sending it to the bot runner, so
 * repeating one that failed is safe. Late replies from an earlier token or an
 * earlier poll are dropped by generation.
 */
import { pending } from '../bots-format.ts';
import type { Bot, BotStatus, BotsView, Outcome } from '../trading/types.ts';
import type { Fetch } from './rest.ts';
import { integer, list, object, text, WireError } from './wire.ts';

export const POLL_MS = 15_000;
export const ACTIVE_POLL_MS = 2_000;
const TIMEOUT_MS = 10_000;

export type BotsEnvironment = {
  fetch: Fetch;
  setTimeout: (callback: () => void, ms: number) => unknown;
  clearTimeout: (handle: unknown) => void;
};

const STATUSES: ReadonlySet<string> = new Set<BotStatus>([
  'starting',
  'running',
  'stopping',
  'stopped',
  'failed',
]);

const SIGNED_OUT = 'Connect your token first.';

/** Backend error codes, as participants should read them. */
const MESSAGES: Record<string, string> = {
  invalid_bot_name: 'Use a name of 1 to 64 printable characters.',
  invalid_strategy: 'The strategy is not valid Python.',
  strategy_too_large: 'The strategy file is larger than 256 KiB.',
  bot_name_taken: 'You already have a bot with this name.',
  account_busy: 'Another of your bots is running. Stop it first.',
  bot_running: 'Stop the bot before deleting it.',
  too_many_bots: 'You can keep at most 10 bots. Delete one first.',
  unknown_bot: 'This bot no longer exists.',
  unknown_instrument: 'The exchange does not list that market.',
  exchange_unavailable: 'The exchange is unreachable. Try again.',
  bot_runner_unavailable:
    'Saved, but the bot runner did not receive it. Try again.',
  bots_unavailable: 'Bots are not available on this server.',
  authentication_required: SIGNED_OUT,
  invalid_token: 'The exchange rejected your token.',
};

function instant(value: unknown, what: string): number {
  const epoch = Date.parse(text(value, what));
  if (Number.isNaN(epoch)) throw new WireError(`Expected ${what}`);
  return epoch;
}

function decodeBot(value: unknown): Bot {
  const raw = object(value, 'bot');
  if (raw.desired !== 'running' && raw.desired !== 'stopped')
    throw new WireError('Expected desired state');
  const status = raw.status == null ? null : text(raw.status, 'bot status');
  if (status != null && !STATUSES.has(status))
    throw new WireError('Expected bot status');
  return {
    id: integer(raw.bot_id, 'bot id'),
    name: text(raw.name, 'bot name'),
    createdAt: instant(raw.created_at, 'creation time'),
    desired: raw.desired,
    status: status as BotStatus | null,
    statusReason:
      raw.status_reason == null ? null : text(raw.status_reason, 'reason'),
    statusAt: raw.status_at == null ? null : instant(raw.status_at, 'time'),
    instrumentId:
      raw.instrument_id == null ? null : text(raw.instrument_id, 'instrument'),
  };
}

export function decodeBots(body: unknown): Bot[] {
  return list(object(body, 'bots').data, 'bots').map(decodeBot);
}

export class BotsFeed {
  private readonly env: BotsEnvironment;
  private readonly base: string;
  private listeners = new Set<() => void>();
  private view: BotsView = { status: 'signed-out' };
  private token: string | null = null;
  private generation = 0;
  private timer: unknown = null;
  private running = false;

  constructor(env: BotsEnvironment, base = '/website') {
    this.env = env;
    this.base = base;
  }

  subscribe = (listener: () => void) => {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  };

  getView = () => this.view;

  // ---- Lifecycle ----

  open() {
    if (this.running) return;
    this.running = true;
    this.refresh();
  }

  close() {
    this.running = false;
    this.generation++;
    this.cancelTimer();
  }

  /** Use the connected token; null signs out. */
  setToken(token: string | null) {
    if (token === this.token) return;
    this.token = token;
    this.view = token ? { status: 'loading' } : { status: 'signed-out' };
    this.publish();
    this.refresh();
  }

  // ---- Commands ----

  register = (name: string, source: string) =>
    this.command(
      'POST',
      '/bots',
      { name, source },
      'Bot registered. Start it when ready.',
    );

  startBot = (id: number, instrumentId: string) =>
    this.command(
      'POST',
      `/bots/${id}/start`,
      { instrument_id: instrumentId },
      'Start requested. The status updates when the bot runner reports.',
    );

  stopBot = (id: number) =>
    this.command(
      'POST',
      `/bots/${id}/stop`,
      null,
      'Stop requested. The status updates when the bot runner reports.',
    );

  deleteBot = (id: number) =>
    this.command('DELETE', `/bots/${id}`, null, 'Bot deleted.');

  private async command(
    method: 'POST' | 'DELETE',
    path: string,
    body: object | null,
    success: string,
  ): Promise<Outcome> {
    const token = this.token;
    if (!token) return { kind: 'rejected', message: SIGNED_OUT };
    let outcome: Outcome;
    try {
      const response = await this.request(method, path, token, body);
      outcome = response.ok
        ? { kind: 'accepted', message: success }
        : { kind: 'rejected', message: await problem(response) };
    } catch {
      outcome = {
        kind: 'unresolved',
        message:
          'No answer from the website. The list shows whether it arrived.',
      };
    }
    if (token === this.token) this.refresh();
    return outcome;
  }

  // ---- Polling ----

  private request(
    method: 'GET' | 'POST' | 'DELETE',
    path: string,
    token: string,
    body: object | null = null,
  ): Promise<Response> {
    const headers: Record<string, string> = {
      Accept: 'application/json',
      Authorization: `Bearer ${token}`,
    };
    if (body) headers['Content-Type'] = 'application/json';
    return this.env.fetch(`${this.base}${path}`, {
      method,
      headers,
      body: body ? JSON.stringify(body) : null,
      cache: 'no-store',
      signal: AbortSignal.timeout(TIMEOUT_MS),
    });
  }

  /** Poll now; any poll still in flight is superseded. */
  private refresh() {
    this.generation++;
    this.cancelTimer();
    if (this.running && this.token) void this.poll();
  }

  private async poll() {
    const generation = this.generation;
    const token = this.token as string;
    let next = POLL_MS;
    try {
      const response = await this.request('GET', '/bots', token);
      if (!response.ok) throw new WireError(`HTTP ${response.status}`);
      const bots = decodeBots(await response.json());
      if (generation !== this.generation) return;
      this.view = { status: 'ready', bots };
      if (bots.some(pending)) next = ACTIVE_POLL_MS;
    } catch {
      if (generation !== this.generation) return;
      // Keep a list already shown through a passing failure.
      if (this.view.status !== 'ready') this.view = { status: 'unavailable' };
    }
    this.publish();
    this.timer = this.env.setTimeout(() => {
      this.timer = null;
      void this.poll();
    }, next);
  }

  private cancelTimer() {
    if (this.timer !== null) this.env.clearTimeout(this.timer);
    this.timer = null;
  }

  private publish() {
    for (const listener of this.listeners) listener();
  }
}

async function problem(response: Response): Promise<string> {
  const fallback = `Request failed (HTTP ${response.status}).`;
  try {
    const body = object(await response.json());
    const message =
      (typeof body.error === 'string' && MESSAGES[body.error]) || fallback;
    return typeof body.detail === 'string'
      ? `${message} ${body.detail}`
      : message;
  } catch {
    return fallback;
  }
}
