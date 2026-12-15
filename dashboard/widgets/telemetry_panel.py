```tsx
/**
 * TelemetryDashboard.tsx
 *
 * Four-panel telemetry widget for the agent task pipeline.
 *
 *   (1) Task-type distribution  — clusters of `normalized_intent` over the last 7 days,
 *                                 with the top clusters that account for 80% of volume
 *                                 flagged as automation candidates.
 *   (2) Latency percentiles     — p50 / p95 / p99 per task type, sparklined over 7 days.
 *   (3) Cost ledger             — prompt/completion tokens and estimated $ per task type per day.
 *   (4) Success-definition audit— NOOP / SUCCESS_DEGRADED counts from the new evaluator,
 *                                 with a warning banner when NOOP > 2% of volume.
 *
 * The aggregation layer (`buildDashboardModel`) is pure so it can be unit-tested and
 * reused by a non-React renderer; the components below are a thin presentation layer.
 */

import { useMemo, useState } from "react";

/* ------------------------------------------------------------------ *
 * Types
 * ------------------------------------------------------------------ */

export type TaskOutcome =
  | "SUCCESS"
  | "SUCCESS_DEGRADED"
  | "NOOP"
  | "FAILURE"
  | "TIMEOUT";

export type EvaluatorVersion = "legacy" | "v2";

export interface TaskRecord {
  id: string;
  /** Epoch milliseconds. Bucketing is done in UTC. */
  ts: number;
  /** Coarse task type used for latency + cost grouping, e.g. "browser", "code_edit". */
  taskType: string;
  /** Free-form intent string; normalized upstream into `normalizedIntent`. */
  normalizedIntent: string;
  latencyMs: number;
  promptTokens: number;
  completionTokens: number;
  /** Estimated USD cost, computed upstream from model pricing tables. */
  costUsd: number;
  outcome: TaskOutcome;
  evaluatorVersion: EvaluatorVersion;
}

export interface IntentCluster {
  intent: string;
  count: number;
  /** Share of total volume, 0..1 */
  share: number;
  /** Running share in descending count order, 0..1 */
  cumulativeShare: number;
  /** True when the cluster is inside the top-5 prefix that reaches 80% of volume. */
  automationCandidate: boolean;
}

export interface LatencySeries {
  taskType: string;
  p50: (number | null)[];
  p95: (number | null)[];
  p99: (number | null)[];
  samples: number[];
  /** Whole-window percentiles, for the summary column. */
  p50Overall: number | null;
  p95Overall: number