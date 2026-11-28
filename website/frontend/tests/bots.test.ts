import assert from 'node:assert/strict';
import test from 'node:test';
import { OVERDUE_MS, statusLabel } from '../src/bots-format.ts';
import {
  ACTIVE_POLL_MS,
  BotsFeed,
  decodeBots,
  POLL_MS,
} from '../src/live/bots.ts';
import { MockBots } from '../src/trading/mock-bots.ts';
import type { Bot } from '../src/trading/types.ts';

const AT = '2026-11-28T12:00:00+00:00';

const wireBot = (fields: Record<string, unknown> = {}) => ({
  bot_id: 1,
  name: 'maker',
  created_at: AT,
  script_sha256: 'ab'.repeat(32),
  desired: 'stopped',
  status: null,
  status_reason: null,
  status_at: null,
  ...fields,
});

type Call = {
  method: string;
  path: string;
  auth: string | null;
  body: unknown;
};
type Reply = { status: number; body: unknown } | 'network';

/** A BotsFeed over scripted replies, with manual timers. */
function harness(reply: (call: Call) => Reply) {
  const calls: Call[] = [];
  const timers: { callback: () => void; ms: number }[] = [];
  const feed = new BotsFeed({
    fetch: async (input, init) => {
      const headers = (init?.headers ?? {}) as Record<string, string>;
      const call = {
        method: init?.method ?? 'GET',
        path: input.replace(/^\/website/, ''),
        auth: headers.Authorization ?? null,
        body: init?.body ? JSON.parse(init.body as string) : null,
      };
      calls.push(call);
      const answer = reply(call);
      if (answer === 'network') throw new TypeError('network');
      const body = answer.status === 204 ? null : JSON.stringify(answer.body);
      return new Response(body, {
        status: answer.status,
      });
    },
    setTimeout: (callback, ms) => {
      timers.push({ callback, ms });
      return timers.length;
    },
    clearTimeout: () => {},
  });
  const settle = async () => {
    for (let i = 0; i < 4; i++) await new Promise((done) => setTimeout(done));
  };
  return { feed, calls, timers, settle };
}

const list = (...bots: unknown[]) => ({
  status: 200,
  body: { account_id: 'alice', data: bots },
});

test('bots decode from the backend wire format', () => {
  const [bot] = decodeBots({
    data: [
      wireBot({
        status: 'failed',
        status_reason: 'callback timed out',
        status_at: AT,
        desired: 'running',
        instrument_id: 'QCX-EUR',
      }),
    ],
  });
  assert.deepEqual(bot, {
    id: 1,
    name: 'maker',
    createdAt: Date.parse(AT),
    desired: 'running',
    status: 'failed',
    statusReason: 'callback timed out',
    statusAt: Date.parse(AT),
    instrumentId: 'QCX-EUR',
  });
  assert.throws(() => decodeBots({ data: [wireBot({ status: 'paused' })] }));
  assert.throws(() => decodeBots({ data: [wireBot({ desired: 'maybe' })] }));
});

test('signed out, the feed asks nothing; a token loads the caller’s bots', async () => {
  const h = harness(() => list(wireBot()));
  h.feed.open();
  await h.settle();
  assert.equal(h.calls.length, 0);
  assert.equal(h.feed.getView().status, 'signed-out');

  h.feed.setToken('alice-token');
  assert.equal(h.feed.getView().status, 'loading');
  await h.settle();
  const view = h.feed.getView();
  assert.equal(view.status, 'ready');
  assert.deepEqual(h.calls[0], {
    method: 'GET',
    path: '/bots',
    auth: 'Bearer alice-token',
    body: null,
  });
  assert.equal(h.timers.at(-1)?.ms, POLL_MS);

  h.feed.setToken(null);
  assert.equal(h.feed.getView().status, 'signed-out');
});

test('the feed polls quickly while a bot is starting or stopping', async () => {
  const h = harness(() =>
    list(wireBot({ desired: 'running', status: 'starting', status_at: AT })),
  );
  h.feed.open();
  h.feed.setToken('alice-token');
  await h.settle();
  assert.equal(h.timers.at(-1)?.ms, ACTIVE_POLL_MS);
});

test('commands post to the backend and refresh the list', async () => {
  const h = harness((call) =>
    call.method === 'POST' ? { status: 201, body: wireBot() } : list(wireBot()),
  );
  h.feed.open();
  h.feed.setToken('alice-token');
  await h.settle();

  const registered = await h.feed.register('maker', 'class Maker: pass\n');
  assert.equal(registered.kind, 'accepted');
  assert.deepEqual(h.calls[1]?.body, {
    name: 'maker',
    source: 'class Maker: pass\n',
  });
  assert.equal((await h.feed.startBot(1, 'QC-EUR')).kind, 'accepted');
  assert.equal((await h.feed.stopBot(1)).kind, 'accepted');
  await h.settle();
  const posts = h.calls.filter((call) => call.method === 'POST');
  assert.deepEqual(
    posts.map((call) => call.path),
    ['/bots', '/bots/1/start', '/bots/1/stop'],
  );
  assert.deepEqual(posts[1]?.body, { instrument_id: 'QC-EUR' });
  // Each command is followed by a fresh GET of the list.
  assert.equal(h.calls.filter((call) => call.method === 'GET').length, 4);
});

test('backend error codes become participant messages', async () => {
  const errors: Record<string, Reply> = {
    '/bots': {
      status: 422,
      body: { error: 'invalid_strategy', detail: 'Line 2: invalid syntax' },
    },
    '/bots/1/start': { status: 409, body: { error: 'account_busy' } },
    '/bots/1/stop': { status: 503, body: { error: 'bot_runner_unavailable' } },
    '/bots/2/start': 'network',
  };
  const h = harness((call) =>
    call.method === 'POST' ? (errors[call.path] as Reply) : list(),
  );
  h.feed.open();
  h.feed.setToken('alice-token');
  await h.settle();

  assert.deepEqual(await h.feed.register('maker', 'def f(:\n'), {
    kind: 'rejected',
    message: 'The strategy is not valid Python. Line 2: invalid syntax',
  });
  assert.match((await h.feed.startBot(1, 'QC-EUR')).message, /Stop it first/);
  assert.match((await h.feed.stopBot(1)).message, /Try again/);
  assert.equal((await h.feed.startBot(2, 'QC-EUR')).kind, 'unresolved');
});

test('a failed poll keeps a list already shown, else shows unavailable', async () => {
  let up = true;
  const h = harness(() => (up ? list(wireBot()) : 'network'));
  h.feed.open();
  h.feed.setToken('alice-token');
  await h.settle();
  up = false;
  h.timers.at(-1)?.callback();
  await h.settle();
  assert.equal(h.feed.getView().status, 'ready');

  h.feed.setToken('carol-token');
  await h.settle();
  assert.equal(h.feed.getView().status, 'unavailable');
});

test('a reply for an earlier token is dropped', async () => {
  let release: () => void = () => {};
  const gate = new Promise<void>((done) => {
    release = done;
  });
  const calls: string[] = [];
  const feed = new BotsFeed({
    fetch: async (_input, init) => {
      const auth = (init?.headers as Record<string, string> | undefined)
        ?.Authorization;
      calls.push(auth ?? '');
      if (auth === 'Bearer alice-token') await gate;
      return new Response(
        JSON.stringify({
          data: [wireBot({ name: auth === 'Bearer alice-token' ? 'a' : 'c' })],
        }),
      );
    },
    setTimeout: () => 0,
    clearTimeout: () => {},
  });
  feed.open();
  feed.setToken('alice-token');
  feed.setToken('carol-token');
  for (let i = 0; i < 4; i++) await new Promise((done) => setTimeout(done));
  release();
  for (let i = 0; i < 4; i++) await new Promise((done) => setTimeout(done));
  const view = feed.getView();
  assert.equal(view.status, 'ready');
  if (view.status === 'ready') assert.equal(view.bots[0]?.name, 'c');
});

test('a pending start with no report becomes "waiting for the bot runner"', () => {
  const bot: Bot = {
    id: 1,
    name: 'maker',
    createdAt: 0,
    desired: 'running',
    status: 'starting',
    statusReason: null,
    statusAt: 0,
    instrumentId: 'QC-EUR',
  };
  assert.equal(statusLabel(bot, OVERDUE_MS), 'Starting…');
  assert.equal(statusLabel(bot, OVERDUE_MS + 1), 'Waiting for the bot runner…');
  assert.equal(
    statusLabel({ ...bot, status: 'running' }, OVERDUE_MS + 1),
    'Running',
  );
  assert.equal(statusLabel({ ...bot, status: null }, 0), 'Never started');
});

test('the mock registry keeps one running bot per account', async () => {
  const bots = new MockBots(false);
  assert.equal((await bots.register('a', 'x = 1')).kind, 'accepted');
  assert.equal((await bots.register('b', 'x = 1')).kind, 'accepted');
  assert.equal((await bots.register('a', 'x = 1')).kind, 'rejected');
  assert.equal((await bots.start(1, 'QC-EUR')).kind, 'accepted');
  assert.equal((await bots.start(2, 'QC-EUR')).kind, 'rejected');
  const view = bots.getView();
  assert.equal(view.status === 'ready' && view.bots[0]?.status, 'starting');
  await bots.stop(1);
  const stopped = bots.getView();
  assert.equal(
    stopped.status === 'ready' && stopped.bots[0]?.status,
    'stopping',
  );
  assert.equal((await bots.start(2, 'QC-EUR')).kind, 'accepted');
});

test('delete sends DELETE and maps the backend refusals', async () => {
  const replies: Record<string, Reply> = {
    '/bots/1': { status: 204, body: null },
    '/bots/2': { status: 409, body: { error: 'bot_running' } },
    '/bots': { status: 409, body: { error: 'too_many_bots' } },
  };
  const h = harness((call) =>
    call.method === 'GET' ? list() : (replies[call.path] as Reply),
  );
  h.feed.open();
  h.feed.setToken('alice-token');
  await h.settle();
  assert.deepEqual(await h.feed.deleteBot(1), {
    kind: 'accepted',
    message: 'Bot deleted.',
  });
  assert.equal(
    h.calls.find((call) => call.path === '/bots/1')?.method,
    'DELETE',
  );
  assert.match((await h.feed.deleteBot(2)).message, /Stop the bot/);
  assert.match((await h.feed.register('x', 'x = 1')).message, /at most 10/);
});

test('the mock keeps at most ten bots and deletes only stopped ones', async () => {
  const bots = new MockBots(false);
  for (let number = 0; number < 10; number++)
    assert.equal(
      (await bots.register(`bot ${number}`, 'x = 1')).kind,
      'accepted',
    );
  assert.match((await bots.register('extra', 'x = 1')).message, /at most 10/);
  await bots.start(1, 'QC-EUR');
  assert.match((await bots.delete(1)).message, /Stop the bot/);
  assert.equal((await bots.delete(2)).kind, 'accepted');
  assert.equal((await bots.register('extra', 'x = 1')).kind, 'accepted');
});
