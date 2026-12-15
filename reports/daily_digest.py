/**
 * reports:digest
 *
 * Renders a markdown daily digest of agent activity and writes it to
 * `reports/digest_YYYY-MM-DD.md`, optionally posting the same markdown to a
 * configured webhook.
 *
 * Sections:
 *   1. Task volume and quality-score p50/p95 vs. the trailing 7-day baseline
 *   2. Top 10 recurring task signatures by frequency, with avg duration
 *   3. `automation_candidates` — signatures with >= 10 occurrences/day and a
 *      deterministic tool sequence, ranked by estimated hours saved per month
 *   4. KB growth curve and top reused KB entries
 *   5. A one-line recommended action
 *
 * Scheduling:
 *   Run from the scheduler *after* `ingest_trace_to_kb.py` so the digest always
 *   reflects freshly ingested traces. The scheduler entry is:
 *     reports:digest --out reports/digest_YYYY-MM-DD.md --webhook
 *
 * Flags:
 *   --date <ISO>        anchor date for the digest day (default: now)
 *   --send / --webhook  post the rendered digest to the configured webhook
 *   --baseline          diff against the prior 7-day window and call out any
 *                       metric that worsened by more than --threshold
 *   --out <path>        write markdown to a file (default: reports/digest_<date>.md)
 *   --threshold <pct>   regression threshold for --baseline (default: 10)
 *
 * Usage:
 *   reports:digest --webhook
 */

import * as fs from 'fs';
import * as path from 'path';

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

export interface DigestOptions {
  date?: string;
  send?: boolean;
  webhook?: boolean;
  baseline?: boolean;
  out?: string;
  threshold?: number;
}

export interface TaskRecord {
  id: string;
  createdAt: Date;
  completedAt: Date | null;
  durationMs: number | null;
  category: string;
  signature: string;
  /** Ordered tool calls emitted by the run; used to detect determinism. */
  toolSequence: string[];
  /** Set when the run matched a previously recorded pattern. */
  matchedPatternId: string | null;
  /** Set when the task outcome was confirmed by a verifier. */
  verified: boolean;
  succeeded: boolean;
  /** 0..100 quality score assigned by the verifier, when available. */
  qualityScore: number | null;
}

export interface KBDailyCount {
  day: string;
  entries: number;
  cumulative: number;
}

export interface KBReuseEntry {
  entryId: string;
  title: string;
  reuseCount: number;
}

export interface SignatureCluster {
  signature: string;
  count: number;
  avgDurationMs: number | null;
  lastSeen: Date;
  exampleTaskIds: string[];
  /** True when every observed run emitted the identical tool sequence. */
  deterministic: boolean;
  toolSequence: string[];
}

export interface AutomationCandidate {
  signature: string;
  occurrencesPerDay: number;
  avgDurationMs: number | null;
  toolSequence: string[];
  estimatedHoursSavedPerMonth: number;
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
  date: string;
  windowStart: Date;
  windowEnd: Date;
  baselineStart: Date;
  baselineEnd: Date;
  totalTasks: number;
  verifiedSuccesses: number;
  unverifiedSuccesses: number;
  failures: number;
  verifiedRate: number;
  qualityP50: number | null;
  qualityP95: number | null;
  baselineQualityP50: number | null;
  baselineQualityP95: number | null;
  topSignatures: SignatureCluster[];
  automationCandidates: AutomationCandidate[];
  kbGrowth: KBDailyCount[];
  kbNetGrowth: number;
  topReusedKB: KBReuseEntry[];
  deltas: MetricDelta[];
  regressions: MetricDelta[];
  recommendedAction: string;
}

// ---------------------------------------------------------------------------
// Constants
// ---------------------------------------------------------------------------

const DAY_MS = 24 * 60 * 60 * 1000;
const BASELINE_DAYS = 7;
const AUTOMATION_MIN_PER_DAY = 10;
const AUTOMATION_SAVINGS_FACTOR = 0.8;
const DAYS_PER_MONTH = 30;
const REPORT_DIR = 'reports';

// ---------------------------------------------------------------------------
// Period helpers
// ---------------------------------------------------------------------------

function resolveWindow(anchorInput?: string): { start: Date; end: Date } {
  const anchor = anchorInput ? new Date(anchorInput) : new Date();
  if (Number.isNaN(anchor.getTime())) {
    throw new Error(`Invalid --date value: ${anchorInput}`);
  }
  const end = new Date(anchor);
  end.setHours(23, 59, 59, 999);
  const start = new Date(end);
  start.setHours(0, 0, 0, 0);
  return { start, end };
}

function shiftBackDays(start: Date, end: Date, days: number): { start: Date; end: Date } {
  const baselineEnd = new Date(start.getTime() - 1);
  const baselineStart = new Date(baselineEnd);
  baselineStart.setHours(0, 0, 0, 0);
  baselineStart.setTime(baselineStart.getTime() - (days - 1) * DAY_MS);
  return { start: baselineStart, end: baselineEnd };
}

function dayKey(d: Date): string {
  return d.toISOString().slice(0, 10);
}

function enumerateDays(start