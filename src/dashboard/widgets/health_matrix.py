/**
 * Health Matrix — dashboard widget.
 *
 * Rows    : task_type
 * Columns : volume | success % | p95 latency | avg cost | KB entry count
 *
 * Rendered from the run ledger. Rows with volume > 20 and success < 100%
 * highlight red; rows with zero KB entries highlight amber and are labelled
 * "unlearned". Clicking a row drills into the last 10 raw runs for that
 * task type.
 *
 * Two sparklines sit under the grid: knowledge_base_entries over time and
 * cumulative_proposals_pending.
 *
 * Default sort: volume descending, so the highest-throughput task types sit
 * at the top-left of the grid.
 *
 * `--alert` makes the widget exit non-zero and print a line per firing rule:
 *   - any row with volume > 20 and success < 100%
 *   - any row with zero KB entries (unlearned)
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
  | "volume"
  | "successRate"
  | "p95Latency"
  | "avgCost"
  | "kbEntryCount";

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
  /** True when the cell participates in a row-level highlight. */
  hot: boolean;
}

type RowFlag = "ok" | "red" | "amber";

export interface HealthMatrixRow {
  taskType: TaskType;
  volume: number;
  successRate: number;
  p95Latency: number;
  avgCost: number;
  kbEntryCount: number;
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
  rule: "row-underperforming" | "row-unlearned" | "kb-entries-growth";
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
    key: "volume",
    label: "Volume",
    short: "Vol",
    direction: "up-is-bad",
    format: (v) => Math.round(v).toLocaleString(),
  },
  {
    key: "successRate",
    label: "Success %",
    short: "Succ",
    direction: "up-is-good",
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
    key: "avgCost",
    label: "Avg cost",
    short: "Cost",
    direction: "up-is-bad",
    format: (v) => Math.round(v).toLocaleString(),
  },
  {
    key: "kbEntryCount",
    label: "KB entry count",
    short: "KB",
    direction: "up-is-good",
    format: (v) => Math.round(v).toLocaleString(),
  },
];

const METRIC_BY_KEY: Record<MetricKey, MetricDef> = METRICS.reduce(
  (acc, m) => {
    acc[m.key] = m;
    return acc;
  },
  {} as Record<MetricKey, MetricDef>,
);

const DRILLDOWN_LIMIT = 10;
const RED_VOLUME_FLOOR = 20;
const KB_GROWTH_FLOOR = 0.05;

/* ------------------------------------------------------------------ */
/* Small numeric helpers                                               */
/* ------------------------------------------------------------------ */

export function median(values: number[]): number {
  if (values.length === 0) return 0;
  const sorted = [...values].sort((