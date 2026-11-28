/**
 * @implemented-ui Display rules for bot status, shared by the Bots view and the live feed.
 */
import type { Bot } from './trading/types.ts';

/** A start or stop with no report after this long is shown as waiting. */
export const OVERDUE_MS = 30_000;
/** How many bots one account may keep; at most one of them runs. */
export const MAX_BOTS = 10;
/** The backend's limit for one strategy file. */
export const MAX_SOURCE_BYTES = 256 * 1024;

/** Whether a start or stop still waits for the bot runner's report. */
export function pending(bot: Bot): boolean {
  return bot.status === 'starting' || bot.status === 'stopping';
}

export function overdue(bot: Bot, now: number): boolean {
  return (
    pending(bot) && bot.statusAt != null && now - bot.statusAt > OVERDUE_MS
  );
}

export function statusLabel(bot: Bot, now: number): string {
  if (overdue(bot, now)) return 'Waiting for the bot runner…';
  switch (bot.status) {
    case null:
      return 'Never started';
    case 'starting':
      return 'Starting…';
    case 'stopping':
      return 'Stopping…';
    case 'running':
      return 'Running';
    case 'stopped':
      return 'Stopped';
    case 'failed':
      return 'Failed';
  }
}

/** CSS Module class for the status label. */
export function statusTone(bot: Bot): string | false {
  if (pending(bot)) return 'pending';
  if (bot.status === 'running') return 'running';
  if (bot.status === 'failed') return 'failed';
  return false;
}
