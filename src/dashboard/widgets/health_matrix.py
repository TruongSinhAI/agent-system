/**
 * Health Matrix — dashboard widget.
 *
 * Rows    : task_type
 * Columns : count | p95 latency | median token cost | retry rate |
 *           kb_hit rate | kb_miss rate
 *
 * Every cell is color-banded against that metric's 14-day rolling baseline for
 * that task_type, so a cell reads as "is this type behaving normally today?"
 * rather than as an absolute number. Clicking a cell drills into the last 20
 * raw tasks for that task_type.
 *
 * Two sparklines sit under the grid: knowledge_base_entries over time and
 * cumulative_proposals_pending.
 *
 * Default sort: count descending, so the highest-throughput task types sit at
 * the top-left of the grid.
 *
 * `--alert` makes the widget exit non-zero and print a line per firing rule:
 *   - any cell exceeds 2x its 14-day baseline
 *   - knowledge_base_entries grows <5% week-over-week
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
  | "count"
  | "p95Latency"
  | "medianTokenCost"
  | "retryRate"
  | "kbHitRate"
  | "kbMissRate";

/** true = bigger is worse, false = bigger is better. */
type Direction = "up-is-bad" | "up-is-good";

interface MetricDef {
  key: MetricKey;
  label: string;
  short: string;
  direction: Direction;
  format: (v: number) => string;
}

interface CellValue {
  value: number;
  baseline: number;
  ratio: number;
  band: Band;
  /** True when ratio > ALERT_RATIO_MULTIPLIER. */
  alert: boolean;
}

type Band = "neutral" | "good" | "watch" | "warn" | "bad";

export interface HealthMatrixRow {
  taskType: TaskType;
  cells: Record<MetricKey, CellValue>;
}

export interface Drilldown {
  taskType: TaskType;
  metric: MetricKey;
  tasks: RawTask[];
}

export interface Alert {
  rule: "cell-baseline" | "kb-entries-growth";
  message: string;
}

export interface HealthMatrixProps {
  tasks: RawTask[];
  kbEntries: KnowledgeEntry[];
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
    key: "count",
    label: "Count",
    short: "Cnt",
    direction: "up-is-bad",
    format: (v) => Math.round(v).toLocaleString(),
  },
  {
    key: "p95Latency",
    label: "p95 latency",
    short: "p95",
    direction: "up-is-bad",
    format: (v) => (v >= 1000 ? `${(v / 1000).toFixed(2)}s` : `${Math.round(v)}ms`),
  },
  {
    key: "medianTokenCost",
    label: "Median token cost",
    short: "Tok",
    direction: "up-is-bad",
    format: (v) => Math.round(v).toLocaleString(),
  },
  {
    key: "retryRate",
    label: "Retry rate",
    short: "Rty",
    direction: "up-is-bad",
    format: (v) => `${(v * 100).toFixed(1)}%`,
  },
  {
    key: "kbHitRate",
    label: "kb_hit rate",
    short: "hit",
    direction: "up-is-good",
    format: (v) => `${(v * 100).toFixed(0)}%`,
  },
  {
    key: "kbMissRate",
    label: "kb_miss rate",
    short: "miss",
    direction: "up-is-bad",
    format: (v) => `${(v * 100).toFixed(0)}%`,
  },
];

const METRIC_BY_KEY: Record<MetricKey, MetricDef> = METRICS.reduce(
  (acc, m) => {
    acc[m.key] = m;
    return acc;
  },
  {} as Record<MetricKey, MetricDef>,
);

const BASELINE_DAYS = 14;
const DRILLDOWN_LIMIT = 20;
const ALERT_RATIO_MULTIPLIER = 2;
const KB_GROWTH_FLOOR = 0.05;

/* ------------------------------------------------------------------ */
/* Small numeric helpers                                               */
/* ------------------------------------------------------------------ */

export function median(values: number[]): number {
  if (values.length === 0) return 0;
  const sorted = [...values].sort((a, b) => a - b);
  const mid = sorted.length >> 1;
  return sorted.length % 2 === 0
    ? (sorted[mid - 1] + sorted[mid]) / 2
    : sorted[mid];
}

export function percentile(values: number[], p: number): number {
  if (values.length === 0) return 0;
  const sorted = [...values].sort((a, b) => a - b);
  const rank = (sorted.length - 1) * p;
  const lo = Math.floor(rank);
  const hi = Math.ceil(rank);
  if (lo === hi) return sorted[lo];
  return