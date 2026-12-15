/**
 * reports:digest
 *
 * Renders a markdown daily digest of agent activity and writes it to
 * `reports/digest-YYYY-MM-DD.md`, optionally posting the same markdown to a
 * configured webhook.
 *
 * Sections:
 *   1. Task volume and quality-score p50/p95 vs. the trailing 7-day baseline
 *   2. Task count split by outcome (success / degraded / failed)
 *   3. Latency p50/p95/p99 per task_type with day-over-day delta
 *   4. Tool-call distribution and top 5 most expensive task types by cost
 *   5. `automation_candidates` — signatures with >= 10 occurrences/day and a
 *      deterministic tool sequence, ranked by estimated hours saved per month
 *   6. KB growth curve, total entry count, and top 5 most-retrieved entries
 *   7. `candidate_rules` — inefficiency-tagged entries seen 3+ times in the
 *      trailing 7 days, proposed as rules ready for `kb promote`
 *   8. A one-line recommended action
 *
 * Scheduling:
 *   Run from the scheduler *after* `ingest_trace_to_kb.py` so the digest always
 *   reflects freshly ingested traces. The cron entry is:
 *     0 6 * * *   reports:digest --out reports/digest-YYYY-MM-DD.md --webhook
 *   The same schedule is registered by `registerDigestCron()` below.
 *
 * Flags:
 *   --date <ISO>        anchor date for the digest day (default: now)
 *   --send / --webhook  post the rendered digest to the configured webhook
 *   --baseline          diff against the prior 7-day window and call out any
 *                       metric that worsened by more than --threshold
 *   --out <path>        write markdown to a file (default: reports/digest-<date>.md)
 *   --threshold <pct>   regression threshold for --baseline (default: 10)
 *   --json              emit the machine-readable digest on stdout instead of
 *                       markdown (still writes the markdown file when --out is
 *                       given, so dashboards and CI can share one run)
 *
 * Dashboard:
 *   The throughput widget slot at `dashboard/widgets/throughput.html` is
 *   refreshed on every run with the day's counts, latency percentiles and
 *   candidate-rule count.
 *
 * Usage:
 *   reports:digest --webhook
 *   reports:digest --json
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
  /** Emit the digest as JSON on stdout instead of markdown. */
  json?: boolean;
}

export interface TaskRecord {
  id: string;
  createdAt: Date;
  completedAt: Date | null;
  durationMs: number | null;
  category: string;
  /** Coarse bucket used for latency grouping (e.g. `browser`, `sql`, `chat`). */
  taskType: string;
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
  /** Billing/usage cost attributed to the run, in USD. */
  costUsd: number;
  /** Tool names invoked, flattened from `toolSequence`. */
  toolCalls: string[];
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

export type TaskOutcome = 'success' | 'degraded' | 'failed';

export interface OutcomeSplit {
  success: number;
  degraded: number;
  failed: number;
  total: number;
  /** success / total, 0..1. */
  successRate: number;
}

export interface LatencyPercentiles {
  p50: number | null;
  p95: number | null;
  p99: number | null;