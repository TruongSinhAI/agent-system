```tsx
import { useEffect, useMemo, useRef, useState } from "react";

/**
 * OpsHealthWidget
 * ---------------
 * A single dashboard widget that renders:
 *  - a 30-day sparkline of tasks/day (bars)
 *  - an overlay of p95 latency (line, right axis)
 *  - an overlay of retry rate (line, right axis, %)
 *  - a threshold alert when daily volume drops >40% vs the trailing 7-day mean
 *  - a threshold alert when retry rate exceeds 5%
 *  - a "knowledge growth" counter (net new knowledge entries, 30d)
 *
 * TaskPatternWidget
 * -----------------
 * A second dashboard widget that renders:
 *  - a 14-day sparkline of tasks/day (bars)
 *  - a stacked bar of task_type distribution per day
 *  - a soft-failure rate line overlay (right axis, %)
 *  - a "top 5 recurring patterns" panel sourced from `core/kb.py` query()
 */

export interface DayPoint {
  /** ISO date (YYYY-MM-DD) */
  date: string;
  /** tasks completed/attempted that day */
  tasks: number;
  /** p95 latency in milliseconds for that day */
  p95LatencyMs: number;
  /** retry rate for that day, 0..1 (e.g. 0.052 === 5.2%) */
  retryRate: number;
  /** net new knowledge entries captured that day */
  knowledgeAdded: number;
}

export interface OpsHealthWidgetProps {
  series: DayPoint[];
  /** number of trailing days used for the baseline mean (default 7) */
  baselineWindow?: number;
  /** relative drop vs baseline that triggers the volume alert (default 0.40) */
  volumeDropThreshold?: number;
  /** retry rate that triggers the retry alert (default 0.05) */
  retryRateThreshold?: number;
  /** optional knowledge counter baseline, for "growth since" reporting */
  knowledgeBaseline?: number;
  onAlert?: (alert: WidgetAlert) => void;
  width?: number;
  height?: number;
}

export interface WidgetAlert {
  kind: "volume-drop" | "retry-rate";
  severity: "warn" | "critical";
  message: string;
  date: string;
  value: number;
  threshold: number;
}

/* ------------------------- task pattern widget types ------------------------- */

/** Per-day task_type counts, e.g. { ingest: 12, reconcile: 4, export: 1 } */
export type TaskTypeCounts = Record<string, number>;

export interface TaskPatternDay {
  /** ISO date (YYYY-MM-DD) */
  date: string;
  /** tasks completed/attempted that day */
  tasks: number;
  /** distribution of tasks by task_type for that day */
  byType: TaskTypeCounts;
  /** soft-failure rate for that day, 0..1 (non-fatal, retried or degraded) */
  softFailureRate: number;
}

export interface RecurringPattern {
  /** stable pattern id from the knowledge base */
  id: string;
  /** human readable pattern title */
  title: string;
  /** number of occurrences in the trailing window */
  occurrences: number;
  /** last seen ISO date (YYYY-MM-DD) */
  lastSeen: string;
  /** 0..1 confidence attached by the KB */
  confidence: number;
}

export interface TaskPatternWidgetProps {
  series: TaskPatternDay[];
  /** trailing window for the sparkline (default 14) */
  windowDays?: number;
  /** soft-failure rate that triggers the alert (default 0.08) */
  softFailureThreshold?: number;
  /** how many recurring patterns to show (default 5) */
  topPatterns?: number;
  /**
   * Top recurring patterns, normally supplied by `core/kb.py` query():
   *   kb.query(kind="pattern", order_by="-occurrences", limit=5)
   * When omitted the panel renders an empty state.
   */
  recurringPatterns?: RecurringPattern[];
  onAlert?: (alert: PatternAlert) => void;
  width?: number;
  height?: number;
}

export interface PatternAlert {
  kind: "soft-failure";
  severity: "warn" | "critical";
  message: string;
  date: string;
  value: number;
  threshold: number;
}

const DEFAULTS = {
  baselineWindow: 7,
  volumeDropThreshold: 0.4,
  retryRateThreshold: 0.05,
  width: 720,
  height: 180,
};

const PATTERN_DEFAULTS = {
  windowDays: 14,
  softFailureThreshold: 0.08,
  topPatterns: 5,
  width: 720,
  height: 240,
};

/** Stable palette for stacked task_type bars. */
const TYPE_COLORS = [
  "#4c8bf5",
  "#37b87c",
  "#f0a13a",
  "#b06bd6",
  "#e2574c",
  "#3fb6c4",
  "#8a93a5",
];

/* ---------------------------------- math --------------------------------- */

const mean = (xs: number[]) => (xs.length ? xs.reduce((a, b) => a + b, 0) / xs.length : 0);

const clamp = (v: number, lo: number, hi: number) => Math.min(hi, Math.max(lo, v));

/** Trailing baseline mean of tasks/day, excluding the day being tested. */
function baselineMean(tasks: number[], i: number, window: number): number {
  const start = Math.max(0, i - window);
  const slice = tasks.slice(start, i);
  return slice.length ? mean(slice) : mean(tasks.slice(0, i + 1));
}

function evaluate(series: DayPoint[], volumeDropThreshold: number, retryRateThreshold: number, baselineWindow: number): WidgetAlert[] {
  const tasks = series.map((d) => d.tasks);
  const alerts: WidgetAlert[] = [];

  series.forEach((d, i) => {
    const base = baselineMean(tasks, i, baselineWindow);
    if (base > 0) {
      const drop = (base - d.tasks) / base;
      if (drop > volumeDropThreshold) {
        alerts.push({
          kind: "volume-drop",
          severity: drop > volumeDropThreshold * 2 ? "critical" : "warn",
          message: `Volume down ${(drop * 100).toFixed(0)}% vs ${baselineWindow}-day mean (${d.tasks} vs ${base.toFixed(0)}/day)`,
          date: d.date,
          value: drop,
          threshold: volumeDropThreshold,
        });
      }
    }
    if (d.retryRate > retryRateThreshold) {
      alerts.push({
        kind: "retry-rate",
        severity: d.retryRate > retryRateThreshold * 2 ? "critical" : "warn",
        message: `Retry rate ${(d.retryRate * 100).toFixed(1)}% exceeds ${(retryRateThreshold * 100).toFixed(0)}% ceiling`,
        date: d.date,
        value: d.retryRate,
        threshold: retryRateThreshold,
      });
    }
  });

  return alerts;
