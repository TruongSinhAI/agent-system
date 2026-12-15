```tsx
// TaskHealthDashboard.tsx
//
// 'Task Health' dashboard widget.
//
// Panels:
//   (a) throughput sparkline        — tasks/hour, last 7 days
//   (b) duration trend              — p50 / p95 per top-5 task_type
//   (c) retry-rate bar chart        — retries / attempts per task_type
//   (d) knowledge base growth curve — entries (bars) + hit-rate (line)
//
// Alerting:
//   A red banner is raised when the p95 duration rises > 25% week-over-week.
//   The banner is raised regardless of the success rate, so a 100% success
//   rate does NOT suppress it.

import React, { useMemo } from 'react';

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

export interface TaskSample {
  /** ISO timestamp of the task completion. */
  ts: string;
  /** Task type, e.g. 'ingest', 'summarize', 'classify'. */
  task_type: string;
  /** Wall-clock duration in milliseconds. */
  duration_ms: number;
  /** Number of retry attempts before the final attempt. */
  retries: number;
  /** Whether the task ultimately succeeded. */
  success: boolean;
}

export interface KnowledgeBaseSample {
  /** ISO date (day granularity). */
  day: string;
  /** Total entries in the knowledge base at end of day. */
  entries: number;
  /** Fraction of lookups that hit, 0..1. */
  hit_rate: number;
}

export interface TaskHealthDashboardProps {
  tasks: TaskSample[];
  knowledgeBase: KnowledgeBaseSample[];
  /** Number of task types to surface in the duration panel. Default 5. */
  topN?: number;
  /** Week-over-week p95 increase that triggers the banner. Default 0.25. */
  p95WowThreshold?: number;
  onPanelSelect?: (panel: 'throughput' | 'duration' | 'retries' | 'kb') => void;
}

// ---------------------------------------------------------------------------
// Small numeric helpers
// ---------------------------------------------------------------------------

const DAY_MS = 24 * 60 * 60 * 1000;

function quantile(sorted: number[], q: number): number {
  if (sorted.length === 0) return 0;
  const pos = (sorted.length - 1) * q;
  const lo = Math.floor(pos);
  const hi = Math.ceil(pos);
  if (lo === hi) return sorted[lo];
  return sorted[lo] + (sorted[hi] - sorted[lo]) * (pos - lo);
}

function p95(values: number[]): number {
  return quantile([...values].sort((a, b) => a - b), 0.95);
}

function p50(values: number[]): number {
  return quantile([...values].sort((a, b) => a - b), 0.5);
}

function fmtMs(ms: number): string {
  if (ms >= 1000) return `${(ms / 1000).toFixed(1)}s`;
  return `${Math.round(ms)}ms`;
}

function fmtPct(v: number): string {
  return `${(v * 100).toFixed(1)}%`;
}

function dayBucket(iso: string): number {
  const t = Date.parse(iso);
  return Math.floor(t / DAY_MS) * DAY_MS;
}

// ---------------------------------------------------------------------------
// Aggregations
// ---------------------------------------------------------------------------

interface ThroughputPoint {
  dayStart: number;
  tasksPerHour: number;
}

interface DurationTrend {
  task_type: string;
  days: { dayStart: number; p50: number; p95: number; n: number }[];
}

interface RetryBar {
  task_type: string;
  retryRate: number;
  attempts: number;
}

interface P95Alert {
  /** True when the banner should be shown. */
  fired: boolean;
  currentP95Ms: number;
  previousP95Ms: number;
  /** Relative increase, e.g. 0.42 for +42%. */
  change: number;
  successRate: number;
  /** Set when the banner fires despite a perfect success rate. */
  successRateIsPerfect: boolean;
}

function buildThroughput(tasks: TaskSample[], days: number): ThroughputPoint[] {
  const now = Math.floor(Date.now() / DAY_MS) * DAY_MS;
  const start = now - (days - 1) * DAY_MS;
  const counts = new Map<number, number>();
  for (let i = 0; i < days; i += 1) counts.set(start + i * DAY_MS, 0);
  for (const t of tasks) {
    const bucket = dayBucket(t.ts);
    if (counts.has(bucket)) counts.set(bucket, (counts.get(bucket) ?? 0) + 1);
  }
  return [...counts.entries()]
    .sort((a, b) => a[0] - b[0])
    .map(([dayStart, n]) => ({ dayStart, tasksPerHour: n / 24 }));
}

function buildDurationTrends(
  tasks: TaskSample[],
  topN: number,
  days: number,
): DurationTrend[] {
  const byType = new Map<string, TaskSample[]>();
  for (const t of tasks) {
    const list = byType.get(t.task_type);
    if (list) list.push(t);
    else byType.set(t.task_type, [t]);
  }

  const top = [...byType.entries()]
    .sort((a, b) => b[1].length - a[1].length)
    .slice(0, topN)
    .map(([task_type]) => task_type);

  const now = Math.floor(Date.now() / DAY_MS) * DAY_MS;
  const start = now - (days - 1) * DAY_MS;

  return top.map((task_type) => {
    const list = byType.get(task_type) ?? [];
    const byDay = new Map<number, number[]>();
    for (let i = 0; i < days; i += 1) byDay.set(start + i * DAY_MS, []);
    for (const t of list) {
      const bucket = dayBucket(t.ts);
      if (byDay.has(bucket)) byDay.get(bucket)!.push(t.duration_ms);
    }
    return {
      task_type,
      days: [...byDay.entries()]
        .sort((a, b) => a[0] - b[0])
        .map(([dayStart, durations]) => ({
          dayStart,
          p50: p50(durations),
          p95: p95(durations),
          n: durations.length,
        })),
    };
  });
}

function buildRetryBars(tasks: TaskSample[]): RetryBar[] {
  const byType = new Map<string, { retries: number; attempts: number }>();
  for (const t of tasks) {
    const acc = byType.get(t.task_type) ?? { retries: 0, attempts: 0 };
    acc.retries += t.retries;
    acc.attempts += t.retries + 1;
    byType.set(t.task_type, acc);
  }
  return [...byType.entries()]
    .map(([task_type, acc]) => ({
      task_type,
      retryRate: acc.attempts === 0 ? 0 : acc.retries /