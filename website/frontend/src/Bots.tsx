/**
 * Bots view: register a strategy file and start or stop the caller's bots.
 * @implemented-ui Registration form (name and a .py file read in the browser),
 *   the bot table with status, failure reason, start/stop and a confirmed
 *   delete, the 10-bot limit, and the
 *   signed-out, loading, unavailable and waiting-for-the-runner states.
 */
import { UnstyledButton } from '@mantine/core';
import { type FormEvent, useRef, useState } from 'react';
import {
  MAX_BOTS,
  MAX_SOURCE_BYTES,
  statusLabel,
  statusTone,
} from './bots-format.ts';
import { newsTime } from './news-format.ts';
import { cx } from './styles';
import { useSource } from './trading/context.tsx';
import type {
  Bot,
  Bots as BotsSource,
  Instrument,
  Outcome,
} from './trading/types.ts';

const VIEW_LABEL = {
  'signed-out': 'Not connected',
  loading: 'Loading…',
  unavailable: 'Unavailable',
  ready: 'Live',
} as const;

/** @implemented-ui The caller's bots from the source. */
export function Bots({ active }: { active: boolean }) {
  const bots = useSource((s) => s.bots);
  return (
    <section data-view="bots" aria-labelledby="bots-title" hidden={!active}>
      <h1 id="bots-title" className={cx('sr-only')} tabIndex={-1}>
        {'Bots'}
      </h1>
      <div className={cx('account-grid')}>
        <div>
          <Register bots={bots} />
        </div>
        <div>
          <BotList bots={bots} />
        </div>
      </div>
    </section>
  );
}

function Feedback({ outcome }: { outcome: Outcome | null }) {
  return (
    <p
      className={cx(
        'inline-feedback',
        outcome != null && outcome.kind !== 'accepted' && 'is-error',
      )}
      role="status"
      aria-live="polite"
    >
      {outcome?.message}
    </p>
  );
}

function SignedOut() {
  return (
    <p className={cx('muted')}>
      {'Connect your token in '}
      <a className={cx('text-link')} href="#account">
        {'API / Account'}
      </a>
      {' to manage your bots.'}
    </p>
  );
}

/** @implemented-ui Reads the chosen file in the browser and registers it. */
function Register({ bots }: { bots: BotsSource }) {
  const [name, setName] = useState('');
  const [file, setFile] = useState<File | null>(null);
  const [busy, setBusy] = useState(false);
  const [feedback, setFeedback] = useState<Outcome | null>(null);
  const fileRef = useRef<HTMLInputElement>(null);
  const full =
    bots.view.status === 'ready' && bots.view.bots.length >= MAX_BOTS;
  const ready = bots.view.status === 'ready' && !full;
  const suggested = file?.name.replace(/\.py$/i, '') ?? '';

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (busy || !ready) return;
    if (!file) {
      setFeedback({
        kind: 'rejected',
        message: 'Choose a strategy file (.py).',
      });
      return;
    }
    if (file.size > MAX_SOURCE_BYTES) {
      setFeedback({
        kind: 'rejected',
        message: 'The strategy file is larger than 256 KiB.',
      });
      return;
    }
    setBusy(true);
    try {
      const result = await bots.register(
        name.trim() || suggested,
        await file.text(),
      );
      setFeedback(result);
      if (result.kind === 'accepted') {
        setName('');
        setFile(null);
        if (fileRef.current) fileRef.current.value = '';
      }
    } catch {
      setFeedback({ kind: 'rejected', message: 'The file could not be read.' });
    } finally {
      setBusy(false);
    }
  }

  return (
    <article className={cx('panel')}>
      <div className={cx('panel-heading')}>
        <div>
          <p className={cx('eyebrow')}>{'01 / NEW BOT'}</p>
          <h2>{'Register a strategy'}</h2>
        </div>
      </div>
      <form className={cx('bots-body')} noValidate onSubmit={submit}>
        <p className={cx('muted')}>
          {
            'One Python file with a BaseStrategy subclass. It runs on the club’s bot runner and trades on your account, so its trades count toward your ranking.'
          }
        </p>
        {bots.view.status === 'signed-out' && <SignedOut />}
        {full && (
          <p className={cx('muted bots-limit')}>
            {`You have ${MAX_BOTS} bots, the most an account can keep. Delete one to register another.`}
          </p>
        )}
        <label className={cx('field-label')} htmlFor="bot-file">
          {'Strategy file'}
        </label>
        <div className={cx('input-with-unit file-field')}>
          <input
            ref={fileRef}
            id="bot-file"
            type="file"
            accept=".py,text/x-python"
            disabled={!ready || busy}
            onChange={(event) => {
              setFile(event.target.files?.[0] ?? null);
              setFeedback(null);
            }}
          />
        </div>
        <label className={cx('field-label')} htmlFor="bot-name">
          {'Name'}
        </label>
        <div className={cx('input-with-unit')}>
          <input
            id="bot-name"
            autoComplete="off"
            maxLength={64}
            placeholder={suggested || 'e.g. Spread maker'}
            value={name}
            disabled={!ready || busy}
            onChange={(event) => {
              setName(event.target.value);
              setFeedback(null);
            }}
          />
        </div>
        <UnstyledButton
          className={cx('button primary bots-submit')}
          type="submit"
          disabled={!ready || busy}
          aria-busy={busy || undefined}
        >
          {'Register bot'} <span aria-hidden="true">{'↗'}</span>
        </UnstyledButton>
        <Feedback outcome={feedback} />
        <p className={cx('small muted bots-note')}>
          {`The file is checked for syntax only; the strategy class is found when the bot starts. An account keeps up to ${MAX_BOTS} bots, and one runs at a time.`}
        </p>
      </form>
    </article>
  );
}

type Command = 'start' | 'stop' | 'delete';
type Act = (bot: Bot, command: Command, instrumentId?: string) => void;

/** @implemented-ui Bot table with start/stop/delete; one command at a time. */
function BotList({ bots }: { bots: BotsSource }) {
  const [busyId, setBusyId] = useState<number | null>(null);
  const [feedback, setFeedback] = useState<Outcome | null>(null);
  /** The bot whose Delete awaits confirmation. */
  const [confirming, setConfirming] = useState<number | null>(null);
  const view = bots.view;
  const now = Date.now();
  const instruments = useSource((s) => s.market.instruments);
  // A bot never started defaults to the market shown on the Trade page.
  const shown = useSource((s) => s.market.instrument?.id ?? null);

  async function act(bot: Bot, command: Command, instrumentId?: string) {
    setConfirming(null);
    setBusyId(bot.id);
    setFeedback(null);
    try {
      setFeedback(
        await (command === 'start'
          ? bots.start(bot.id, instrumentId ?? '')
          : bots[command](bot.id)),
      );
    } finally {
      setBusyId(null);
    }
  }

  return (
    <article className={cx('panel')}>
      <div className={cx('panel-heading')}>
        <div>
          <p className={cx('eyebrow')}>{'02 / YOUR BOTS'}</p>
          <h2>
            {'Bots'}
            {view.status === 'ready' && (
              <span className={cx('count')}>
                {`${view.bots.length} / ${MAX_BOTS}`}
              </span>
            )}
          </h2>
        </div>
        <span
          className={cx('meta-label', view.status === 'ready' && 'positive')}
        >
          {VIEW_LABEL[view.status]}
        </span>
      </div>
      <div className={cx('table-scroll')}>
        <table className={cx('data-table bots-table')}>
          <thead>
            <tr>
              <th scope="col">{'Name'}</th>
              <th scope="col">{'Market'}</th>
              <th scope="col">{'Status'}</th>
              <th scope="col">{'Updated'}</th>
              <th scope="col">
                <span className={cx('sr-only')}>{'Actions'}</span>
              </th>
            </tr>
          </thead>
          <tbody id="bots-body">
            {view.status !== 'ready' ? (
              <tr>
                <td className={cx('empty-cell')} colSpan={5}>
                  {view.status === 'signed-out'
                    ? 'Connect your token to see your bots.'
                    : view.status === 'loading'
                      ? 'Loading your bots…'
                      : 'Bots are unavailable right now. Retrying…'}
                </td>
              </tr>
            ) : view.bots.length === 0 ? (
              <tr>
                <td className={cx('empty-cell')} colSpan={5}>
                  {'No bots yet. Register a strategy to create one.'}
                </td>
              </tr>
            ) : (
              view.bots.map((bot) => (
                <BotRow
                  key={bot.id}
                  bot={bot}
                  now={now}
                  disabled={busyId !== null}
                  busy={busyId === bot.id}
                  confirming={confirming === bot.id}
                  confirm={(on) => setConfirming(on ? bot.id : null)}
                  act={act}
                  instruments={instruments}
                  shown={shown}
                />
              ))
            )}
          </tbody>
        </table>
      </div>
      <div className={cx('bots-feedback')}>
        <Feedback outcome={feedback} />
      </div>
    </article>
  );
}

function BotRow({
  bot,
  now,
  disabled,
  busy,
  confirming,
  confirm,
  act,
  instruments,
  shown,
}: {
  bot: Bot;
  now: number;
  disabled: boolean;
  busy: boolean;
  confirming: boolean;
  confirm: (on: boolean) => void;
  act: Act;
  instruments: readonly Instrument[];
  shown: string | null;
}) {
  const updated = bot.statusAt ?? bot.createdAt;
  const failed = bot.status === 'failed';
  const startable = bot.desired === 'stopped' || failed;
  const [picked, setPicked] = useState<string | null>(null);
  const market = picked ?? bot.instrumentId ?? shown;
  return (
    <tr data-bot-id={bot.id}>
      <td>{bot.name}</td>
      <td>
        {startable && instruments.length > 1 ? (
          <select
            className={cx('instrument-select bot-market')}
            aria-label={`Market for ${bot.name}`}
            value={market ?? ''}
            disabled={disabled}
            onChange={(event) => setPicked(event.target.value)}
          >
            {instruments.map((item) => (
              <option key={item.id} value={item.id}>
                {item.id}
              </option>
            ))}
          </select>
        ) : (
          <span className={cx('muted')}>
            {(startable ? market : bot.instrumentId) ?? '—'}
          </span>
        )}
      </td>
      <td>
        <span className={cx('bot-status', statusTone(bot))}>
          {statusLabel(bot, now)}
        </span>
        {failed && bot.statusReason && (
          <span className={cx('bot-reason')}>{bot.statusReason}</span>
        )}
      </td>
      <td>
        <time dateTime={new Date(updated).toISOString()}>
          {newsTime(updated, now)}
        </time>
      </td>
      <td>
        <span className={cx('bot-actions')} aria-busy={busy || undefined}>
          {confirming ? (
            <>
              <UnstyledButton
                className={cx('cancel-button danger-quiet')}
                type="button"
                disabled={disabled}
                aria-label={`Confirm deleting ${bot.name}`}
                onClick={() => act(bot, 'delete')}
              >
                {'Delete'}
              </UnstyledButton>
              <UnstyledButton
                className={cx('cancel-button')}
                type="button"
                aria-label={`Keep ${bot.name}`}
                onClick={() => confirm(false)}
              >
                {'Keep'}
              </UnstyledButton>
            </>
          ) : (
            <BotCommands
              bot={bot}
              disabled={disabled}
              confirm={confirm}
              act={act}
              market={market}
            />
          )}
        </span>
      </td>
    </tr>
  );
}

function BotCommands({
  bot,
  disabled,
  confirm,
  act,
  market,
}: {
  bot: Bot;
  disabled: boolean;
  confirm: (on: boolean) => void;
  act: Act;
  /** The instrument a start runs the bot on. */
  market: string | null;
}) {
  const failed = bot.status === 'failed';
  return (
    <>
      {(bot.desired === 'stopped' || failed) && (
        <UnstyledButton
          className={cx('cancel-button')}
          type="button"
          disabled={disabled || market === null}
          aria-label={`${failed ? 'Restart' : 'Start'} ${bot.name}`}
          onClick={() => market && act(bot, 'start', market)}
        >
          {failed ? 'Restart' : 'Start'}
        </UnstyledButton>
      )}
      {bot.desired === 'running' && (
        <UnstyledButton
          className={cx('cancel-button')}
          type="button"
          disabled={disabled}
          aria-label={`Stop ${bot.name}`}
          onClick={() => act(bot, 'stop')}
        >
          {'Stop'}
        </UnstyledButton>
      )}
      {bot.desired === 'stopped' && (
        <UnstyledButton
          className={cx('cancel-button')}
          type="button"
          disabled={disabled}
          aria-label={`Delete ${bot.name}`}
          onClick={() => confirm(true)}
        >
          {'Delete'}
        </UnstyledButton>
      )}
    </>
  );
}
