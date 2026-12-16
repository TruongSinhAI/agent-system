/**
 * Health Matrix — dashboard widget.
 *
 * Rows    : task_type
 * Columns : success % | p95_duration | avg_tokens | retry_rate | kb_hit_rate
 *
 * Rendered from the run ledger over a rolling 7-day window. Cells are
 * coloured red / amber / green:
 *   - red   : success < 100% at volume >= RED_VOLUME_FLOOR, or
 *             p95_duration > 3x the 30-day median for that task_type
 *   - amber : p95_duration > 2x the 30-day median for that task_type, or
 *             retry_rate > RETRY_RATE_CEILING (5%) — amber even at 100%
 *             success, because retries are a leading indicator
 *   - green : everything else
 *
 * The 30-day median per task_type is the baseline for the p95 multiplier;
 * it is computed from `baseline` when supplied and otherwise derived from
 * the supplied `tasks`.
 *
 * A footer line reports knowledge-base coverage:
 *   "KB coverage: X% of tasks matched a rule"
 *
 * Two sparklines sit under the grid: knowledge_base_entries over time and
 * cumulative_proposals_pending.
 *
 * Default sort: volume descending, so the highest-throughput task types sit
 * at the top-left of the grid.
 *
 * `--alert` makes the widget exit non-zero and print a line per firing rule:
 *   - any row with volume > 20 and success < 100%
 *   - any row with p95_duration > 2x its 30-day median
 *   - any row with retry_rate > 5%
 *   - any row with zero KB entries (unlearned)
 *   - knowledge_base_entries grows <5% week-over-week
 *
 * Registered in `src/dashboard/layout.py` under WIDGETS as
 * `("health_matrix", HealthMatrix, span=2, row=1)`.
 */

import React, {
  useCallback,
  useMemo,
  useState,
} from "react";

/* ------------------------------------------------------------------ */
/* Types                                                               */
/* ------------------------------------------------------------------ */

export type TaskType = string;

export interface RawTask {
  id: string;
  task_type: TaskType;
  started_at: string; // ISO-8601
  outcome: "success" | "soft_failure" | "hard_failure";
  retries: number;
  latency_ms: number;
  token_cost: number;
  /** Knowledge entry the task was matched against, if any. */
  knowledge_entry_id?: string | null;
  /** Fallback match signal when the task carries tags instead of an id. */
  knowledge_tags?: string[];
}

export interface KnowledgeEntry {
  id: string;
  keys: string[];
}

/** Daily series point used by the two sparklines. */
export interface SeriesPoint {
  day: string; // YYYY-MM-DD
  value: number;
}

export type MetricKey =
  | "successRate"
  | "p95Duration"
  | "avgTokens"
  | "retryRate"
  | "kbHitRate";

/** true = bigger is worse, false = bigger is better. */
type Direction = "up-is-bad" | "up-is-good";

interface MetricDef {
  key: MetricKey;
  label: string;
  short: string;
  direction: Direction;
  format: (v: number) => string;
}

type CellFlag = "red" | "amber" | "green";

interface CellValue {
  value: number;
  flag: CellFlag;
  /** Human-readable reason, empty for green cells. */
  reason: string;
}

type RowFlag = "ok" | "red" | "amber";

export interface HealthMatrixRow {
  taskType: TaskType;
  volume: number;
  successRate: number;
  p95Duration: number;
  avgTokens: number;
  retryRate: number;
  kbHitRate: number;
  /** 30-day median p95 for this task_type, used by the amber multiplier. */
  p95Baseline: number;
  cells: Record<MetricKey, CellValue>;
  flag: RowFlag;
  /** "unlearned" when the row has zero KB entries. */
  note: string | null;
}

export interface Drilldown {
  taskType: TaskType;
  tasks: RawTask[];
}

export interface Alert {
  rule:
    | "row-underperforming"
    | "row-latency-drift"
    | "row-retry-spike"
    | "row-unlearned"
    | "kb-entries-growth";
  message: string;
}

export interface HealthMatrixProps {
  tasks: RawTask[];
  kbEntries: KnowledgeEntry[];
  /**
   * Optional pre-computed 30-day p95 median per task_type. When omitted the
   * baseline is derived from `tasks` itself.
   */
  baseline?: Record<TaskType, number>;
  /** knowledge_base_entries per day, oldest first. */
  kbEntriesSeries: SeriesPoint[];
  /** cumulative_proposals_pending per day, oldest first. */
  proposalsSeries: SeriesPoint[];
  /** `--alert`: report firing rules instead of rendering silently. */
  alert?: boolean;
}

/* ------------------------------------------------------------------ */
/* Metric definitions                                                  */
/* ------------------------------------------------------------------ */

const METRICS: MetricDef[] = [
  {
    key: "successRate",
    label: "Success %",
    short: "Succ",
    direction: "up-is-good",
    format: (v) => `${(v * 100).toFixed(1)}%`,
  },
  {
    key: "p95Duration",
    label: "p95 duration",
    short: "p95",
    direction: "up-is-bad",
    format: (v) => (v >= 1000 ? `${(v / 1000).toFixed(2)}s` : `${Math.round(v)}ms`),
  },
  {
    key: "avgTokens",
    label: "Avg tokens",
    short: "Tok",
    direction: "up-is-bad",
    format: (v) => Math.round(v).toLocaleString(),
  },
  {
    key: "retryRate",
    label: "Retry rate",
    short: "Retry",
    direction: "up-is-bad",
    format: (v) => `${(v * 100).toFixed(1)}%`,
  },
  {
    key: "kbHitRate",
    label: "KB hit rate",
    short: "KB",
    direction: "up-is-good",
    format: (v) => `${(v * 100).toFixed(1)}%`,
  },
