```ts
/**
 * reports:digest
 *
 * Renders a markdown daily/weekly digest of agent activity:
 *   - total tasks
 *   - verified vs unverified success split
 *   - p50 / p95 task duration + 7-day trend
 *   - knowledge base (KB) growth curve
 *   - reuse rate (% of tasks matched to a prior pattern)
 *   - top 5 task categories by volume
 *   - novelty backlog: top 10 signature clusters seen < 3 times
 *
 * Flags:
 *   --period daily|weekly   digest window (default: daily)
 *   --date <ISO>            anchor date for the period (default: now)
 *   --send                  post the rendered digest to the configured channel
 *   --baseline              diff against the prior period and call out any
 *                           metric that worsened by more than 10%
 *   --out <path>            write markdown to a file instead of stdout
 *   --channel <id>          override the configured channel for --send
 *   --threshold <pct>       regression threshold for --baseline (default: 10)
 *
 * Usage:
 *   reports:digest --period weekly --baseline --send
 */

import type { ChannelAdapter } from '../adapters/channel';
import { getChannelAdapter } from '../adapters/channel';
import { taskStore } from '../data/task-store';
import { kbStore } from '../data/kb-store';
import { signatureStore } from '../data/signature-store';
import { config } from '../config';
import { logger } from '../util/logger';

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

export type Period = 'daily' | 'weekly';

export interface DigestOptions {
  period?: Period;
  date?: string;
  send?: boolean;
  baseline?: boolean;
  out?: string;
  channel?: string;
  threshold?: number;
}

export interface TaskRecord {
  id: string;
  createdAt: Date;
  completedAt: Date | null;
  durationMs: number | null;
  category: string;
  signature: string;
  /** Set when the run matched a previously recorded pattern. */
  matchedPatternId: string | null;
  /** Set when the task outcome was confirmed by a verifier. */
  verified: boolean;
  succeeded: boolean;
}

export interface KBDailyCount {
  day: string;
  entries: number;
  cumulative: number;
}

export interface SignatureCluster {
  signature: string;
  count: number;
  lastSeen: Date;
  exampleTaskIds: string[];
}

export interface MetricDelta {
  key: string;
  label: string;
  current: number | null;
  previous: number | null;
  /** Percent change (current vs previous). Positive = increase. */
  changePct: number | null;
  /** True when the metric moved in the wrong direction past the threshold. */
  regressed: boolean;
  direction: 'higher-is-better' | 'lower-is-better';
}

export interface Digest {
  period: Period;
  windowStart: Date;
  windowEnd: Date;
  priorStart: Date | null;
  priorEnd: Date | null;
  totalTasks: number;
  verifiedSuccesses: number;
  unverifiedSuccesses: number;
  failures: number;
  verifiedRate: number;
  p50DurationMs: number | null;
  p95DurationMs: number | null;
  durationTrend: Array<{ day: string; p50: number | null; p95: number | null }>;
  kbGrowth: KBDailyCount[];
  kbNetGrowth: number;
  reuseRate: number;
  reuseCount: number;
  topCategories: Array<{ category: string; count: number }>;
  noveltyBacklog: SignatureCluster[];
  deltas: MetricDelta[];
  regressions: MetricDelta[];
}

// ---------------------------------------------------------------------------
// Period helpers
// ---------------------------------------------------------------------------

const DAY_MS = 24 * 60 * 60 * 1000;

function resolveWindow(period: Period, anchorInput?: string): { start: Date; end: Date } {
  const anchor = anchorInput ? new Date(anchorInput) : new Date();
  if (Number.isNaN(anchor.getTime())) {
    throw new Error(`Invalid --date value: ${anchorInput}`);
  }
  const end = new Date(anchor);
  end.setHours(23, 59, 59, 999);
  const start = new Date(end);
  if (period === 'weekly') {
    start.setTime(end.getTime() - 6 * DAY_MS);
  }
  start.setHours(0, 0, 0, 0);
  return { start, end };
}

function shiftWindow(start: Date, end: Date, period: Period): { start: Date; end: Date } {
  const span = end.getTime() - start.getTime();
  const priorEnd = new Date(start.getTime() - 1);
  const priorStart = new Date(priorEnd.getTime() - span);
  if (period === 'weekly') {
    priorStart.setHours(0, 0, 0, 0);
    priorEnd.setHours(23, 59, 59, 999);
  }
  return { start: priorStart, end: priorEnd };
}

function dayKey(d: Date): string {
  return d.toISOString().slice(0, 10);
}

function enumerateDays(start: Date, end: Date): string[] {
  const out: string[] = [];
  for (let t = start.getTime(); t <= end.getTime(); t += DAY_MS) {
    out.push(dayKey(new Date(t)));
  }
  return out;
}

// ---------------------------------------------------------------------------
// Statistics helpers
// ---------------------------------------------------------------------------

function percentile(sorted: number[], p: number): number | null {
  if (sorted.length === 0) return null;
  if (sorted.length === 1) return sorted[0];
  const rank = (p / 100) * (sorted.length - 1);
  const lo = Math.floor(rank);
  const hi = Math.ceil(rank);
  if (lo === hi) return sorted[lo];
  const frac = rank - lo;
  return sorted[lo] * (1 - frac) + sorted[hi] * frac;
}

function pct(part: number, whole: number): number {
  if (whole <= 0) return 0;
  return (part / whole) * 100;
}

function fmtMs(ms: number | null): string {
  if (ms === null) return 'n/a';
  if (ms < 1000) return `${Math.round(ms)}ms`;
  const s = ms / 1000;
  if (s < 90) return `${s.toFixed(1)}s`;
  const m = s / 60;
  if (m < 90) return `${m.toFixed(1)}m`;
  return `${(m / 60).toFixed(1)}h`;
}

function fmtPct(n: number | null): string {
  return n === null ? 'n/a' : `${n.toFixed(1)}%`;
}

function fmtInt(n: number | null): string {
  return n === null ? 'n/a' : String(Math.round(n));
}

function deltaPct(current: number | null, previous: number | null): number | null {
  if (current === null || previous === null) return null;
  if (previous === 0) return current === 0