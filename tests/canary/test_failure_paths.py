/**
 * failure-path canary suite
 *
 * Deliberately exercises the error-handling branches of the client daily so
 * that they are never "green but untested". Each fault is injected, then we
 * assert three things:
 *   1. the retry/backoff schedule that was actually applied,
 *   2. the typed error that ultimately surfaced,
 *   3. the log entry that was emitted for the failure.
 *
 * Tagged `failure-path` so it can run independently of the happy-path suite.
 */

import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

import {
  Client,
  TimeoutError,
  ServerError,
  MalformedPayloadError,
  MissingFileError,
  PermissionDeniedError,
  type RetryAttempt,
} from '../../src/client';
import { LogSink, readEntries } from '../../src/log';
import { CANARY_LAST_HIT_FILE, noteCanaryHit, stalenessWarning } from './canary-state';

const TAG = 'failure-path';

const BACKOFF_MS = [100, 200, 400]; // base 100ms, x2, max 3 retries

function makeClient(log: LogSink, overrides: Partial<Parameters<typeof Client.prototype.fetch>>[0] = {}) {
  return new Client({
    retries: 3,
    backoff: BACKOFF_MS,
    log,
    ...overrides,
  });
}

describe('failure-path canary', () => {
  let log: LogSink;
  let dir: string;

  beforeEach(async () => {
    vi.useFakeTimers();
    log = new LogSink();
    dir = await mkdtemp(join(tmpdir(), 'canary-'));
  });

  afterEach(async () => {
    vi.useRealTimers();
    await rm(dir, { recursive: true, force: true });
  });

  it('timeout → retries with backoff, throws TimeoutError, logs entry', async () => {
    const client = makeClient(log, {
      transport: async () => {
        await vi.advanceTimersByTimeAsync(30_000);
        throw new Error('socket hang up');
      },
    });

    const attempts: RetryAttempt[] = [];
    client.on('retry', (a) => attempts.push(a));

    await expect(client.get('/slow')).rejects.toBeInstanceOf(TimeoutError);

    expect(attempts.map((a) => a.delayMs)).toEqual(BACKOFF_MS);
    const entries = await readEntries(log);
    expect(entries).toHaveLength(1);
    expect(entries[0]).toMatchObject({ level: 'error', kind: 'timeout', path: '/slow' });
  });

  it('500 response → retries with backoff, throws ServerError, logs entry', async () => {
    const client = makeClient(log, {
      transport: async () => ({ status: 500, body: 'boom' }),
    });

    const attempts: RetryAttempt[] = [];
    client.on('retry', (a) => attempts.push(a));

    await expect(client.get('/flaky')).rejects.toMatchObject({
      name: 'ServerError',
      status: 500,
    });
    expect(attempts.map((a) => a.delayMs)).toEqual(BACKOFF_MS);

    const entries = await readEntries(log);
    expect(entries).toHaveLength(1);
    expect(entries[0]).toMatchObject({ level: 'error', kind: 'status', status: 500 });
  });

  it('malformed payload → no retry, throws MalformedPayloadError, logs entry', async () => {
    const client = makeClient(log, {
      transport: async () => ({ status: 200, body: '{not json' }),
    });

    const attempts: RetryAttempt[] = [];
    client.on('retry', (a) => attempts.push(a));

    await expect(client.get('/bad')).rejects.toBeInstanceOf(MalformedPayloadError);
    expect(attempts).toHaveLength(0); // parse failures are not retried

    const entries = await readEntries(log);
    expect(entries).toHaveLength(1);
    expect(entries[0]).toMatchObject({ level: 'error', kind: 'parse' });
  });

  it('missing file → throws MissingFileError, logs entry', async () => {
    const client = makeClient(log);

    await expect(client.read(join(dir, 'does-not-exist.json'))).rejects.toBeInstanceOf(
      MissingFileError,
    );

    const entries = await readEntries(log);
    expect(entries).toHaveLength(1);
    expect(entries[0]).toMatchObject({ level: 'error', kind: 'missing-file' });
  });

  it('permission denial → throws PermissionDeniedError, logs entry', async () => {
    const path = join(dir, 'locked.json');
    await writeFile(path, '{}');
    const client = makeClient(log);

    await expect(client.read(path, { mode: 'r+' })).rejects.toBeInstanceOf(PermissionDeniedError);

    const entries = await readEntries(log);
    expect(entries).toHaveLength(1);
    expect(entries[0]).toMatchObject({ level: 'error', kind: 'permission' });
  });

  it('records a canary hit so the suite is not stale', async () => {
    await noteCanaryHit(CANARY_LAST_HIT_FILE, new Date());
  });
});

/**
 * Schedule + staleness policy.
 *
 * Runs daily at 06:15 UTC, independently of the happy-path suite. If no
 * canary has hit in 7 days, the branch coverage it guards is considered
 * "green but untested" and a warning is emitted (non-fatal).
 */
export const canarySchedule = {
  cron: '15 6 * * *',
  timezone: 'UTC',
  tags: [TAG],
  staleAfterDays: 7,
  onStale: (days: number) =>
    console.warn(
      `[${TAG}] warning: no canary hit in ${days} days — error-handling branches are green but untested`,
    ),
};

export async function checkCanaryFreshness(): Promise<void> {
  const warning = await stalenessWarning(CANARY_LAST_HIT_FILE, canarySchedule.staleAfterDays);
  if (warning) canarySchedule.onStale(warning.days);
}