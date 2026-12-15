```tsx
import React, { useMemo, useState } from "react";

/**
 * KB Growth & Reuse dashboard widget.
 *
 * Panels:
 *  1. 30-day sparkline of knowledge entries per day (total + daily new).
 *  2. Top 10 knowledge entries by reuse count, each with a last-used timestamp.
 *  3. Coverage gaps: task_types with high volume and zero matching knowledge
 *     entries, each with a one-click "promote to playbook" action.
 *  4. Knowledge Compounding: paired 30-day sparklines for KB entry count
 *     (with day-over-day delta) and reuse rate (with a 60% target line).
 *
 * Routing: mounted at /dashboard#kb (see DASHBOARD_KB_ANCHOR).
 * Digest:  rendered into the daily digest email via buildKbDigestSection().
 */

export interface KnowledgeSeriesPoint {
  /** ISO date (YYYY-MM-DD) */
  date: string;
  /** Total KB entries existing at end of this day */
  entryCount: number;
  /** Entries created on this day */
  newEntries: number;
}

export interface KnowledgeEntryReuse {
  /** Stable knowledge entry id */
  id: string;
  /** Entry title */
  title: string;
  /** Number of times the entry was applied to a task */
  reuseCount: number;
  /** ISO timestamp of the most recent reuse */
  lastUsedAt: string;
}

export interface CoverageGap {
  /** Task type with no matching knowledge entries */
  taskType: string;
  /** Volume of tasks of this type in the window */
  volume: number;
  /** Optional sample task ids backing the gap, for the promote payload */
  sampleTaskIds?: string[];
  /** Suggested playbook title; falls back to the task type string */
  suggestedTitle?: string;
}

export interface KnowledgeCoverage {
  /** Tasks executed today */
  tasksToday: number;
  /** Tasks today that matched an existing knowledge entry */
  matchedToday: number;
}

export interface KnowledgeCoverageWidgetProps {
  series: KnowledgeSeriesPoint[];
  coverage: KnowledgeCoverage;
  /** Top knowledge entries by reuse; sliced to REUSE_LIMIT internally */
  reuse: KnowledgeEntryReuse[];
  /** Task types with high volume and zero matching knowledge entries */
  gaps: CoverageGap[];
  /** Invoked by the "promote to playbook" action on a coverage gap */
  onPromote?: (gap: CoverageGap) => void;
}

/** Anchor used by the dashboard router to deep-link this widget. */
export const DASHBOARD_KB_ANCHOR = "kb";

/** Number of days rendered by every sparkline in this widget. */
export const KB_WINDOW_DAYS = 30;

/** Reuse leaderboard is capped to this many rows. */
export const REUSE_LIMIT = 10;

/** Target line drawn under the reuse-rate series. */
export const REUSE_TARGET_RATE = 0.6;

/* ------------------------------------------------------------------ */
/* Knowledge Compounding                                              */
/* ------------------------------------------------------------------ */

/**
 * One day of the four Knowledge Compounding series.
 *
 * All rates are fractions in [0, 1]; all medians are per-task.
 */
export interface KnowledgeCompoundingPoint {
  /** ISO date (YYYY-MM-DD) */
  date: string;
  /** Series 1a — KB entries existing at end of day */
  entryCount: number;
  /** Series 1b — day-over-day change in entryCount */
  entryDelta: number;
  /** Series 2 — share of tasks that hit >=1 KB entry at prompt assembly */
  hitRate: number;
  /** Series 3a — median prompt tokens for KB-hit tasks */
  hitMedianTokens: number;
  /** Series 3b — median prompt tokens for KB-miss tasks */
  missMedianTokens: number;
  /** Series 3c — median wall-clock duration (ms) for KB-hit tasks */
  hitMedianDurationMs: number;
  /** Series 3d — median wall-clock duration (ms) for KB-miss tasks */
  missMedianDurationMs: number;
  /** Series 4 — soft-failure rate for the day */
  softFailureRate: number;
  /** KB-hit tasks executed this day (denominator for tokens saved) */
  hitTasks: number;
}

export interface KnowledgeCompoundingWidgetProps {
  /** 30 daily points, oldest first */
  points: KnowledgeCompoundingPoint[];
  /** Optional override of the rendered window (defaults to KB_WINDOW_DAYS) */
  windowDays?: number;
  /** Optional target line for the hit-rate series (defaults to REUSE_TARGET_RATE) */
  hitRateTarget?: number;
}

/**
 * tokens saved = sum over KB-hit tasks of (miss_median_tokens - hit_tokens).
 *
 * Computed per day as hitTasks * (missMedianTokens - hitMedianTokens), clamped
 * at zero per day so that days where hits were larger than misses do not
 * cancel out genuinely saved tokens on other days.
 */
export function computeTokensSaved(points: KnowledgeCompoundingPoint[]): number {
  return points.reduce((total, p) => {
    const perTask = p.missMedianTokens - p.hitMedianTokens;
    return total + Math.max(0, perTask) * p.hitTasks;
  }, 0);
}

/** Percent change of the last point's entryCount vs. the prior day. */
function lastDeltaPct(points: KnowledgeCompoundingPoint[]): number | null {
  if (points.length < 2) return null;
  const prev = points[points.length - 2].entryCount;
  if (prev === 0) return null;
  return (points[points.length - 1].entryCount - prev) / prev;
}

function pct(v: number): string {
  return `${(v * 100).toFixed(1)}%`;
}

function compact(n: number): string {
  return new Intl.NumberFormat("en-US", { notation: "compact" }).format(n);
}

/** Minimal inline sparkline; keeps the widget free of chart dependencies. */
function Sparkline({
  values,
  target,
  stroke = "#2f6fed",
}: {
  values: number[];
  target?: number;
  stroke?: string;
}) {
  if (values.length === 0) return null;
  const w = 240;
  const h = 40;
  const max = Math.max(...values, target ?? -Infinity, 1);
  const min = Math.min(...values, 0);
  const span = max - min || 1;
  const x = (i: number) => (i / Math.max(1, values.length - 1)) * w;
  const y = (v: number) => h - ((v - min) / span) * h;
  const path = values.map((v, i) => `${i === 0 ? "M