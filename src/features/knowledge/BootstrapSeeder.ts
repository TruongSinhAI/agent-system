```ts
/**
 * src/knowledge/bootstrap.ts
 *
 * One-time (and nightly) bootstrap for the knowledge base.
 *
 * Instead of waiting for live traffic to accumulate entries, this module seeds
 * the store from artifacts that already exist in the repository:
 *
 *   logs  -> the last 30 days of task logs, grouped by `task_type`,
 *            written as `common_workflow` entries
 *   docs  -> every `config/*.yaml` file and every README document,
 *            written as `system_config` entries
 *   tools -> the `tool/registry` manifest,
 *            written as `capability_map` entries
 *
 * Every write is an idempotent upsert keyed on a content hash, so re-running
 * the bootstrap (manually or from the nightly job) never duplicates entries and
 * only touches records whose content actually changed.
 */

import { createHash } from 'node:crypto';
import { readFile, readdir, stat } from 'node:fs/promises';
import { join, resolve } from 'node:path';

import { parse as parseYaml } from 'yaml';

import { knowledgeBase } from '../knowledge/store';
import { taskLogReader } from '../logs/reader';
import { registryManifest } from '../tool/registry';
import { schedule } from './index';

/* -------------------------------------------------------------------------- */
/* Types                                                                      */
/* -------------------------------------------------------------------------- */

export type BootstrapSource = 'logs' | 'docs' | 'tools';

export const ALL_SOURCES: readonly BootstrapSource[] = ['logs', 'docs', 'tools'];

export type KnowledgeKind = 'common_workflow' | 'system_config' | 'capability_map';

export interface BootstrapOptions {
  /** Sources to ingest. Defaults to all of them. */
  sources?: BootstrapSource[];
  /** Lookback window for task logs. Defaults to 30 days. */
  logWindowDays?: number;
  /** Repository root. Defaults to `process.cwd()`. */
  root?: string;
  /** Emit per-source counts instead of writing. */
  dryRun?: boolean;
  /** Injected for tests. */
  store?: KnowledgeStore;
  now?: () => Date;
}

export interface BootstrapResult {
  startedAt: string;
  finishedAt: string;
  sources: BootstrapSource[];
  /** Entries produced by each source. */
  produced: Record<BootstrapSource, number>;
  /** Entries created, updated, and left untouched. */
  inserted: number;
  updated: number;
  unchanged: number;
  dryRun: boolean;
  errors: Array<{ source: BootstrapSource; path: string; message: string }>;
}

interface KnowledgeStore {
  upsert(input: UpsertInput): Promise<'inserted' | 'updated' | 'unchanged'>;
}

interface UpsertInput {
  kind: KnowledgeKind;
  key: string;
  contentHash: string;
  body: string;
  meta: Record<string, unknown>;
}

interface Candidate {
  kind: KnowledgeKind;
  key: string;
  body: string;
  meta: Record<string, unknown>;
}

/* -------------------------------------------------------------------------- */
/* Helpers                                                                    */
/* -------------------------------------------------------------------------- */

const DAY_MS = 24 * 60 * 60 * 1000;
const DEFAULT_LOG_WINDOW_DAYS = 30;

/** Stable content hash used as the idempotency key for upserts. */
export function contentHash(...parts: Array<string | object>): string {
  const h = createHash('sha256');
  for (const part of parts) {
    h.update(typeof part === 'string' ? part : JSON.stringify(part));
    h.update('\u0000');
  }
  return h.digest('hex');
}

function parseSources(raw: string | undefined): BootstrapSource[] {
  if (!raw) return [...ALL_SOURCES];
  const wanted = raw
    .split(',')
    .map((s) => s.trim().toLowerCase())
    .filter(Boolean) as BootstrapSource[];
  const unknown = wanted.filter((s) => !ALL_SOURCES.includes(s));
  if (unknown.length) {
    throw new Error(
      `unknown --source value(s): ${unknown.join(', ')} (expected: ${ALL_SOURCES.join(', ')})`,
    );
  }
  return wanted.length ? wanted : [...ALL_SOURCES];
}

async function safeRead(path: string): Promise<string | null> {
  try {
    return await readFile(path, 'utf8');
  } catch {
    return null;
  }
}

async function listDir(dir: string): Promise<string[]> {
  try {
    const entries = await readdir(dir, { withFileTypes: true });
    return entries.map((e) => join(dir, e.name));
  } catch {
    return [];
  }
}

/* -------------------------------------------------------------------------- */
/* Source 1: task logs -> common_workflow                                     */
/* -------------------------------------------------------------------------- */

interface TaskLogRecord {
  task_type: string;
  created_at: string;
  steps?: string[];
  outcome?: 'success' | 'failure';
  duration_ms?: number;
}

/**
 * Reads the last `windowDays` of task logs and collapses them into one
 * `common_workflow` entry per `task_type`.
 */
async function ingestLogs(opts: Required<Pick<BootstrapOptions, 'logWindowDays' | 'now'>>): Promise<Candidate[]> {
  const cutoff = new Date(opts.now().getTime() - opts.logWindowDays * DAY_MS);
  const records = await taskLogReader.query({ since: cutoff.toISOString() });

  const grouped = new Map<string, TaskLogRecord[]>();
  for (const rec of records as TaskLogRecord[]) {
    if (!rec?.task_type) continue;
    const bucket = grouped.get(rec.task_type);
    if (bucket) bucket.push(rec);
    else grouped.set(rec.task_type, [rec]);
  }

  const candidates: Candidate[] = [];
  for (const [taskType, entries] of grouped) {
    const stepCounts = new Map<string, number>();
    let successes = 0;
    let totalDuration = 0;
    let durationSamples = 0;

    for (const e of entries) {
      for (const step of e.steps ?? []) {
        stepCounts.set(step, (stepCounts.get(step) ?? 0) + 1);
      }
      if (e.outcome === 'success') successes += 1;
      if (typeof e.duration_ms === 'number') {
        totalDuration += e.duration_ms;
        durationSamples += 1;
      }
    }

    const dominantSteps = [...stepCounts.entries()]
      .sort((a, b) => b[1] - a[1])
      .slice(0, 12)
      .map(([step]) => step);

    const body = [
      `Workflow: ${taskType}`,
      `Observed runs (last ${opts.logWindowDays}d): ${entries.length}`,
      `Success rate: ${entries.length ? (successes / entries.length).toFixed(2) : 'n/a'}`,
      `Mean duration (ms): ${durationSamples ? Math.round(totalDuration / durationSamples) : 'n/a'}`,
      '',
      'Frequent steps:',
      ...dominantSteps.map((s) => `  - ${s}`),
    ].join('\n');

    candidates.push({
      kind: 'common_workflow',
      key: `common_workflow:${taskType}`,
      body,
      meta: {
        task_type: taskType,
        runs: entries.length,
        success_rate: entries.length ? successes / entries.length : null,
        dominant_steps: dominantSteps,
        window_days: opts.logWindowDays,
        window_start: cutoff.toISOString(),
      },
    });
  }

  return candidates