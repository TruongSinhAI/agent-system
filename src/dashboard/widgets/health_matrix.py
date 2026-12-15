```tsx
/**
 * Health Matrix — dashboard widget.
 *
 * Rows    : task_type
 * Columns : volume | success rate | soft-failure rate | p95 latency |
 *           median token cost | KB coverage
 *
 * Every cell is color-banded against that metric's 7-day rolling median for
 * that task_type, so a cell reads as "is this type behaving normally today?"
 * rather than as an absolute number. Clicking a cell drills into the last 20
 * raw tasks for that task_type.
 *
 * Default sort: volume descending, so the highest-throughput task types sit at
 * the top-left of the grid.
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

export type MetricKey =
  | "volume"
  | "successRate"
  | "softFailureRate"
  | "p95Latency"
  | "medianTokenCost"
  | "kbCoverage";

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
  median: number;
  ratio: number;
  band: Band;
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

/* ------------------------------------------------------------------ */
/* Metric definitions                                                  */
/* ------------------------------------------------------------------ */

const METRICS: MetricDef[] = [
  {
    key: "volume",
    label: "Volume",
    short: "Vol",
    direction: "up-is-bad",
    format: (v) => Math.round(v).toLocaleString(),
  },
  {
    key: "successRate",
    label: "Success rate",
    short: "Succ",
    direction: "up-is-good",
    format: (v) => `${(v * 100).toFixed(1)}%`,
  },
  {
    key: "softFailureRate",
    label: "Soft-failure rate",
    short: "Soft",
    direction: "up-is-bad",
    format: (v) => `${(v * 100).toFixed(1)}%`,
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
    key: "kbCoverage",
    label: "KB coverage",
    short: "KB",
    direction: "up-is-good",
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

const ROLLING_DAYS = 7;
const DRILLDOWN_LIMIT = 20;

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
  return sorted[lo] + (sorted[hi] - sorted[lo]) * (rank - lo);
}

function dayKey(iso: string): string {
  return iso.slice(0, 10);
}

/* ------------------------------------------------------------------ */
/* Banding                                                             */
/* ------------------------------------------------------------------ */

/**
 * Band a metric against its 7-day rolling median.
 *
 * Ratios are expressed "in the bad direction": for up-is-bad metrics the ratio
 * is value/median, for up-is-good metrics it is median/value, so a ratio above
 * 1 always means "worse than the rolling median".
 */
export function bandFor(value: number, medianValue: number, direction: Direction): Band {
  if (!Number.isFinite(value) || !Number.isFinite(medianValue) || medianValue === 0) {
    return "neutral";
  }
  const ratio =
    direction === "up-is-b