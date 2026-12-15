```tsx
import React, { useMemo, useState } from "react";

/**
 * Knowledge & Coverage dashboard widget.
 *
 * Panels:
 *  1. 30-day sparkline of KB entry count and daily new entries.
 *  2. Coverage gauge: % of today's tasks that matched an existing playbook.
 *  3. Knowledge gaps: top 5 task intents with occurrences >= 3 and no matching
 *     playbook, each with a one-click "promote to playbook" action.
 */

export interface KnowledgeSeriesPoint {
  /** ISO date (YYYY-MM-DD) */
  date: string;
  /** Total KB entries existing at end of this day */
  entryCount: number;
  /** Entries created on this day */
  newEntries: number;
}

export interface KnowledgeGap {
  intent: string;
  occurrences: number;
  /** Optional sample task ids backing the intent, for the promote payload */
  sampleTaskIds?: string[];
  /** Suggested playbook title; falls back to the intent string */
  suggestedTitle?: string;
}

export interface KnowledgeCoverage {
  /** Tasks executed today */
  tasksToday: number;
  /** Tasks today that matched an existing playbook */
  matchedToday: number;
}

export interface KnowledgeCoverageWidgetProps {
  series: KnowledgeSeriesPoint[];
  coverage: KnowledgeCoverage;
  gaps: KnowledgeGap[];
  onPromote?: (gap: KnowledgeGap) => void | Promise<void>;
  onOpenEntry?: (date: string) => void;
  className?: string;
}

const GAP_MIN_OCCURRENCES = 3;
const GAP_LIMIT = 5;
const SPARKLINE_DAYS = 30;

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

/* ------------------------------------------------------------------ */
/* panel 1: sparkline                                                  */
/* ------------------------------------------------------------------ */

function SparklinePanel({
  series,
  onOpenEntry,
}: {
  series: KnowledgeSeriesPoint[];
  onOpenEntry?: (date: string) => void;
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
        <h3 className="kc-panel__title">KB growth</h3>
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
          <linearGradient id="kc-spark-fill" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#4f8cff" stopOpacity="0.35" />
            <stop offset="100%" stopColor="#4f8cff" stopOpacity="0" />
          </linearGradient>
        </defs>
        <path d={totalPath.area} fill="url(#kc-spark-fill)" />
        <path
          d={totalPath.line}
          fill="none"
          stroke="#4f8cff"
          strokeWidth="2"
          strokeLinejoin="round"
          strokeLinecap="round"
        />
        <path
          d={newPath.line}
          fill="none"
          stroke="#22c08a"
          strokeWidth="1.5"
          strokeDasharray="3 3"
          strokeLinejoin="round"
          strokeLinecap="round"
        />
      </svg>

      <dl className="kc-stats">
        <div className="kc-stat">
          <dt>Total entries</dt>
          <dd>{latest?.entryCount ?? 0}</dd>
        </div>
        <div className="kc-stat">
          <dt>New (30d)</dt>
          <dd>{created30d}</dd>
        </div>
        <div className="kc-stat">
          <dt>Net growth</dt>
          <dd>
            {netGrowth >= 0 ? "+" : ""}
            {netGrowth}
          </dd>
        </div>
      </dl>

      <ul className="kc-legend">
        <li>
          <span className="kc-swatch kc-swatch--total" aria-hidden="true" />
          entry count
        </li>
        <li>
          <span className="kc-swatch kc-swatch--new" aria-hidden="true" />
          daily new
        </li>
      </ul>

      {latest && onOpenEntry && (
        <button
          type="button"
          className="kc-link"
          onClick={() => onOpenEntry(latest.date)}
        >
          Open latest day
        </button>
      )}
    </section>
  );
}

/* ------------------------------------------------------------------ */
/* panel 2: coverage gauge                                             */
/* ------------------------------------------------------------------ */

function CoverageGauge({ coverage }: { coverage: KnowledgeCoverage }) {
  const value = pct(coverage.matchedToday, coverage.tasksToday);
  const R = 52;
  const CIRC = Math.PI * R; // half circle
  const dash = (value / 100) * CIRC;

  const tone = value >= 70 ? "good" : value >= 40 ? "warn" : "bad";

  return (
    <section
      className={`kc-panel kc-panel--gauge kc-panel--${tone}`}
      aria-label="Playbook coverage for today"
    >
      <header className="kc-panel__head">
        <h3 className