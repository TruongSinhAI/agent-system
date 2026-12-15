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
  topReused: KnowledgeEntryReuse[];
  gaps: CoverageGap[];
  onPromote?: (gap: CoverageGap) => void | Promise<void>;
  onOpenEntry?: (id: string) => void;
  onOpenDate?: (date: string) => void;
  className?: string;
}

const GAP_MIN_VOLUME = 5;
const GAP_LIMIT = 8;
const REUSE_LIMIT = 10;
const SPARKLINE_DAYS = 30;

/** Anchor for /dashboard#kb */
export const DASHBOARD_KB_ANCHOR = "kb";

/* ------------------------------------------------------------------ */
/* helpers                                                             */
/* ------------------------------------------------------------------ */

function pct(numerator: number, denominator: number): number {
  if (denominator <= 0) return 0;
  return Math.min(100, Math.max(0, (numerator / denominator) * 100));
}

function buildSparklinePaths(
  values: number[],
  width: number,
  height: number,
  pad = 2
): { line: string; area: string } {
  if (values.length === 0) return { line: "", area: "" };
  const min = Math.min(...values);
  const max = Math.max(...values);
  const span = max - min || 1;
  const innerW = width - pad * 2;
  const innerH = height - pad * 2;
  const step = values.length > 1 ? innerW / (values.length - 1) : 0;

  const pts = values.map((v, i) => {
    const x = pad + i * step;
    const y = pad + innerH - ((v - min) / span) * innerH;
    return [x, y] as const;
  });

  const line = pts
    .map(([x, y], i) => `${i === 0 ? "M" : "L"}${x.toFixed(2)},${y.toFixed(2)}`)
    .join(" ");
  const area =
    line +
    ` L${pts[pts.length - 1][0].toFixed(2)},${(height - pad).toFixed(2)}` +
    ` L${pts[0][0].toFixed(2)},${(height - pad).toFixed(2)} Z`;

  return { line, area };
}

function formatLastUsed(iso: string, now: Date = new Date()): string {
  const then = new Date(iso);
  if (Number.isNaN(then.getTime())) return "—";
  const mins = Math.round((now.getTime() - then.getTime()) / 60000);
  if (mins < 1) return "just now";
  if (mins < 60) return `${mins}m ago`;
  const hours = Math.round(mins / 60);
  if (hours < 24) return `${hours}h ago`;
  const days = Math.round(hours / 24);
  if (days < 30) return `${days}d ago`;
  return then.toISOString().slice(0, 10);
}

/* ------------------------------------------------------------------ */
/* panel 1: sparkline                                                  */
/* ------------------------------------------------------------------ */

function SparklinePanel({
  series,
  onOpenDate,
}: {
  series: KnowledgeSeriesPoint[];
  onOpenDate?: (date: string) => void;
}) {
  const window = useMemo(() => series.slice(-SPARKLINE_DAYS), [series]);

  const totals = useMemo(
    () => window.map((p) => p.entryCount),
    [window]
  );
  const news = useMemo(() => window.map((p) => p.newEntries), [window]);

  const W = 320;
  const H = 72;
  const totalPath = useMemo(
    () => buildSparklinePaths(totals, W, H),
    [totals]
  );
  const newPath = useMemo(() => buildSparklinePaths(news, W, H), [news]);

  const latest = window[window.length - 1];
  const created30d = news.reduce((a, b) => a + b, 0);
  const first = window[0];
  const netGrowth = latest && first ? latest.entryCount - first.entryCount : 0;

  return (
    <section className="kc-panel kc-panel--sparkline" aria-label="KB growth, last 30 days">
      <header className="kc-panel__head">
        <h3 className="kc-panel__title">Entries per day</h3>
        <span className="kc-panel__sub">last 30 days</span>
      </header>

      <svg
        className="kc-spark"
        viewBox={`0 0 ${W} ${H}`}
        width="100%"
        height={H}
        role="img"
        aria-label={`Total KB entries ${latest?.entryCount ?? 0}, ${created30d} new in 30 days`}
      >
        <defs>
          <linearGradient id="kc-spark-fill" x1