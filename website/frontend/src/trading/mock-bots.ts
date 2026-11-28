/**
 * @mock-backend Simulated bot registry and bot runner for the mock build.
 * A start is reported `running` after a short delay and a stop `stopped`;
 * strategy files stay in memory and never run. Mirrors the website backend's
 * rules: at most 10 bots with unique names, one wanted running, and only
 * stopped bots can be deleted.
 */
import { MAX_BOTS, MAX_SOURCE_BYTES, pending } from '../bots-format.ts';
import type { Bot, BotsView, Outcome } from './types.ts';

const START_DELAY_MS = 1500;
const STOP_DELAY_MS = 800;

const rejected = (message: string): Outcome => ({ kind: 'rejected', message });

export class MockBots {
  private bots: Bot[] = [];
  private nextId = 1;
  private view: BotsView = { status: 'ready', bots: [] };
  private listeners = new Set<() => void>();

  constructor(sample: boolean) {
    if (sample) {
      const at = Date.now() - 40 * 60_000;
      this.bots = [
        {
          id: this.nextId++,
          name: 'Spread maker',
          createdAt: at,
          desired: 'running',
          status: 'running',
          statusReason: null,
          statusAt: at,
          instrumentId: 'QC-EUR',
        },
      ];
      this.view = { status: 'ready', bots: this.bots };
    }
  }

  subscribe = (listener: () => void) => {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  };

  getView = () => this.view;

  register = async (name: string, source: string): Promise<Outcome> => {
    if (this.bots.length >= MAX_BOTS)
      return rejected('You can keep at most 10 bots. Delete one first.');
    const trimmed = name.trim();
    if (!trimmed || trimmed.length > 64)
      return rejected('Use a name of 1 to 64 printable characters.');
    if (new TextEncoder().encode(source).length > MAX_SOURCE_BYTES)
      return rejected('The strategy file is larger than 256 KiB.');
    if (this.bots.some((bot) => bot.name === trimmed))
      return rejected('You already have a bot with this name.');
    this.update([
      ...this.bots,
      {
        id: this.nextId++,
        name: trimmed,
        createdAt: Date.now(),
        desired: 'stopped',
        status: null,
        statusReason: null,
        statusAt: null,
        instrumentId: null,
      },
    ]);
    return {
      kind: 'accepted',
      message: 'Bot registered. Start it when ready.',
    };
  };

  start = async (id: number, instrumentId: string): Promise<Outcome> => {
    const bot = this.bots.find((item) => item.id === id);
    if (!bot) return rejected('This bot no longer exists.');
    if (this.bots.some((item) => item.id !== id && item.desired === 'running'))
      return rejected('Another of your bots is running. Stop it first.');
    if (
      bot.desired !== 'running' ||
      !(pending(bot) || bot.status === 'running')
    )
      this.change(id, { desired: 'running', status: 'starting', instrumentId });
    setTimeout(() => this.report(id, 'running'), START_DELAY_MS);
    return {
      kind: 'accepted',
      message:
        'Start requested. The status updates when the bot runner reports.',
    };
  };

  stop = async (id: number): Promise<Outcome> => {
    const bot = this.bots.find((item) => item.id === id);
    if (!bot) return rejected('This bot no longer exists.');
    const alive = bot.status === 'starting' || bot.status === 'running';
    this.change(id, {
      desired: 'stopped',
      status: alive ? 'stopping' : 'stopped',
    });
    if (alive) setTimeout(() => this.report(id, 'stopped'), STOP_DELAY_MS);
    return {
      kind: 'accepted',
      message:
        'Stop requested. The status updates when the bot runner reports.',
    };
  };

  delete = async (id: number): Promise<Outcome> => {
    const bot = this.bots.find((item) => item.id === id);
    if (!bot) return rejected('This bot no longer exists.');
    if (bot.desired === 'running')
      return rejected('Stop the bot before deleting it.');
    this.update(this.bots.filter((item) => item.id !== id));
    return { kind: 'accepted', message: 'Bot deleted.' };
  };

  /** The simulated runner's report; ignored once the user asked otherwise. */
  private report(id: number, status: 'running' | 'stopped') {
    const bot = this.bots.find((item) => item.id === id);
    if (bot?.desired === status) this.change(id, { status });
  }

  private change(id: number, fields: Partial<Bot>) {
    this.update(
      this.bots.map((bot) =>
        bot.id === id
          ? { ...bot, statusReason: null, statusAt: Date.now(), ...fields }
          : bot,
      ),
    );
  }

  private update(bots: Bot[]) {
    this.bots = bots;
    this.view = { status: 'ready', bots };
    for (const listener of this.listeners) listener();
  }
}
