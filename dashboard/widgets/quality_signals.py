```tsx
// NearMissEfficiencyWidget.tsx
//
// Replaces the bare success-rate tile with a four-series "Near-Miss &
// Efficiency" dashboard widget covering a rolling 14-day window.
//
// Series plotted:
//   1. retry_count      — retries per task (bar)
//   2. duration p50/p95 — task duration percentiles (line, ms)
//   3. token_cost       — token cost per task (line, tokens)
//   4. interventions    — manual-override / human-intervention count (bar)
//
// Near-miss rule: a task is flagged when retries > 0 OR duration > 2x p50.
// Flagged tasks are listed in the side panel, newest first.

import { useMemo, useState } from "react";
import {
  Bar,
  Brush,
  CartesianGrid,
  ComposedChart,
  Legend,
  Line,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";

// ---------------------------------------------------------------- types

export interface TaskRecord {
  id: string;
  /** ISO timestamp of task completion. */
  completedAt: string;
  /** Number of retries before success/terminal failure. */
  retries: number;
  /** Wall-clock task duration in milliseconds. */
  durationMs: number;
  /** Total tokens consumed by the task. */
  tokenCost: number;
  /** Manual overrides or human interventions applied to the task. */
  interventions: number;
  /** Optional label used in the side panel. */
  label?: string;
}

export interface NearMiss {
  task: TaskRecord;
  day: string;
  reasons: string[];
  /** durationMs / p50 for that day, when the duration rule fired. */
  durationRatio: number | null;
}

export interface DayBucket {
  day: string;
  retries: number;
  durationP50: number;
  durationP95: number;
  tokenCost: number;
  interventions: number;
  taskCount: number;
  nearMissCount: number;
}

const WINDOW_DAYS = 14;
const NEAR_MISS_DURATION_FACTOR = 2;

// ------------------------------------------------------------ utilities

const DAY_MS = 24 * 60 * 60 * 1000;

function dayKey(iso: string): string {
  return iso.slice(0, 10);
}

function lastNdays(end: Date, n: number): string[] {
  const out: string[] = [];
  const base = new Date(end.getTime());
  base.setUTCHours(0, 0, 0, 0);
  for (let i = n - 1; i >= 0; i -= 1) {
    out.push(new Date(base.getTime() - i * DAY_MS).toISOString().slice(0, 10));
  }
  return out;
}

/** Linear-interpolated percentile over an already-sorted numeric array. */
function percentile(sorted: number[], p: number): number {
  if (sorted.length === 0) return 0;
  if (sorted.length === 1) return sorted[0];
  const idx = (sorted.length - 1) * p;
  const lo = Math.floor(idx);
  const hi = Math.ceil(idx);
  if (lo === hi) return sorted[lo];
  return sorted[lo] + (sorted[hi] - sorted[lo]) * (idx - lo);
}

function fmtDuration(ms: number): string {
  if (ms < 1000) return `${Math.round(ms)}ms`;
  if (ms < 60_000) return `${(ms / 1000).toFixed(1)}s`;
  return `${(ms / 60_000).toFixed(1)}m`;
}

function fmtNumber(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}k`;
  return String(Math.round(n));
}

// ------------------------------------------------------- aggregation

export function buildDayBuckets(
  tasks: TaskRecord[],
  days: string[],
): { buckets: DayBucket[]; p50ByDay: Map<string, number> } {
  const byDay = new Map<string, TaskRecord[]>();
  for (const d of days) byDay.set(d, []);

  for (const t of tasks) {
    const k = dayKey(t.completedAt);
    const bucket = byDay.get(k);
    if (bucket) bucket.push(t);
  }

  const p50ByDay = new Map<string, number>();
  const buckets: DayBucket[] = days.map((day) => {
    const rows = byDay.get(day) ?? [];
    const durations = rows.map((r) => r.durationMs).sort((a, b) => a - b);
    const p50 = percentile(durations, 0.5);
    const p95 = percentile(durations, 0.95);
    p50ByDay.set(day, p50);

    return {
      day,
      retries: rows.reduce((s, r) => s + r.retries, 0),
      durationP50: p50,
      durationP95: p95,
      tokenCost: rows.reduce((s, r) => s + r.tokenCost, 0),
      interventions: rows.reduce((s, r) => s + r.interventions, 0),
      taskCount: rows.length,
      nearMissCount: 0,
    };
  });

  return { buckets, p50ByDay };
}

export function flagNearMisses(
  tasks: TaskRecord[],
  p50ByDay: Map<string, number>,
): NearMiss[] {
  const out: NearMiss[] = [];

  for (const task of tasks) {
    const day = dayKey(task.completedAt);
    const p50 = p50ByDay.get(day) ?? 0;
    const ratio = p50 > 0 ? task.durationMs / p50 : 0;
    const reasons: string[] = [];

    if (task.retries > 0) reasons.push(`${task.retries} retr${task.retries === 1 ? "y" : "ies"}`);
    if (p50 > 0 && task.durationMs > NEAR_MISS_DURATION_FACTOR * p50) {
      reasons.push(`${ratio.toFixed(1)}x p50`);
    }
    if (reasons.length === 0) continue;

    out.push({ task, day, reasons, durationRatio: p50 > 0 ? ratio : null });
  }

  return out.sort((a, b) => (a.task.completedAt < b.task.completedAt ? 1 : -1));
}

// ---------------------------------------------------------- component

export interface NearMissEfficiencyWidgetProps {
  tasks: TaskRecord[];
  /** Defaults to now; injectable for deterministic tests. */
  now?: Date;
  /** Series toggled off are hidden from the chart but still aggregated. */
  hiddenSeries?: Set<string>;
  onNearMissSelect?: (task: TaskRecord) => void;
}

const SERIES = [
  { key: "retries", label: "Retries", color: "#f59e0b" },
  { key: "durationP50", label: "Duration p50", color: "#38bdf8" },
  { key: "durationP95", label: "Duration p95", color: "#818cf8" },
  { key: "tokenCost", label: "Token cost", color: "#34d399" },
  { key: "interventions", label: "Interventions", color: "#f472b6" },
] as const;

export function NearMissEfficiencyWidget({
