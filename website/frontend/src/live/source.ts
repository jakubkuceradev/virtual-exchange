/**
 * @implemented-ui Live TradingSource: the exchange through the same-origin
 * /exchange proxy, and competition data and bots from the website backend under /website.
 * One LiveSession, CompetitionFeed and BotsFeed per app; all start on mount.
 * The token stays in memory; the feeds see it only while an identity is known.
 */
import {
  useEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
} from 'react';
import type { TradingSource } from '../trading/types.ts';
import { BotsFeed } from './bots.ts';
import { CompetitionFeed } from './competition.ts';
import { createRest } from './rest.ts';
import type { SocketLike } from './session.ts';
import { LiveSession } from './session.ts';

const BASE = '/exchange';

function socketUrl() {
  const scheme = location.protocol === 'https:' ? 'wss' : 'ws';
  return `${scheme}://${location.host}${BASE}/ws`;
}

export function createBrowserSession() {
  return new LiveSession({
    rest: createRest(BASE),
    openSocket: () => new WebSocket(socketUrl()) as unknown as SocketLike,
    setTimeout: (callback, ms) => window.setTimeout(callback, ms),
    clearTimeout: (handle) => window.clearTimeout(handle as number),
    random: Math.random,
    schedule,
    now: Date.now,
    randomBytes: (bytes) => crypto.getRandomValues(bytes),
  });
}

export function createBrowserFeed() {
  return new CompetitionFeed({
    fetch: (input, init) => fetch(input, init),
    now: Date.now,
    setTimeout: (callback, ms) => window.setTimeout(callback, ms),
    clearTimeout: (handle) => window.clearTimeout(handle as number),
  });
}

export function createBrowserBots() {
  return new BotsFeed({
    fetch: (input, init) => fetch(input, init),
    setTimeout: (callback, ms) => window.setTimeout(callback, ms),
    clearTimeout: (handle) => window.clearTimeout(handle as number),
  });
}

/** Frame-coalesced publishing; hidden tabs publish once when shown again. */
function schedule(callback: () => void) {
  requestAnimationFrame(() => callback());
}

export function useLiveSource(): TradingSource {
  const [session] = useState(createBrowserSession);
  const [feed] = useState(createBrowserFeed);
  const [botsFeed] = useState(createBrowserBots);
  const token = useRef<string | null>(null);
  useEffect(() => {
    session.start();
    feed.start();
    botsFeed.open();
    return () => {
      session.stop();
      feed.stop();
      botsFeed.close();
    };
  }, [session, feed, botsFeed]);
  const view = useSyncExternalStore(session.subscribe, session.getView);
  const competition = useSyncExternalStore(feed.subscribe, feed.getView);
  const botsView = useSyncExternalStore(botsFeed.subscribe, botsFeed.getView);
  const accountId = view.identity?.accountId ?? null;
  useEffect(() => {
    feed.setToken(accountId ? token.current : null);
    botsFeed.setToken(accountId ? token.current : null);
  }, [feed, botsFeed, accountId]);
  const bots = useMemo(
    () => ({
      view: botsView,
      register: botsFeed.register,
      start: botsFeed.startBot,
      stop: botsFeed.stopBot,
      delete: botsFeed.deleteBot,
    }),
    [botsFeed, botsView],
  );
  const commands = view.commands;
  const trading = useMemo(
    () => ({
      busy: commands.busy,
      unresolved: commands.unresolved,
      feedback: commands.feedback,
      checkUnresolved: session.checkUnresolved,
      dismissUnresolved: commands.canDismiss ? session.dismissUnresolved : null,
      clearFeedback: session.clearFeedback,
      submit: session.submit,
      cancel: session.cancel,
    }),
    [session, commands],
  );
  const controls = useMemo(
    () => ({
      connect: (value: string) => {
        token.current = value;
        return session.connect(value);
      },
      disconnect: () => {
        token.current = null;
        feed.setToken(null);
        botsFeed.setToken(null);
        session.disconnect();
      },
    }),
    [session, feed, botsFeed],
  );
  return useMemo(
    () => ({
      kind: 'live',
      identity: view.identity,
      market: view.market,
      news: view.news,
      account: view.account,
      notice: view.notice,
      trading,
      selectInstrument: session.selectInstrument,
      session: controls,
      competition,
      bots,
      samples: null,
    }),
    [view, trading, controls, competition, bots, session.selectInstrument],
  );
}
