/**
 * metrics-dashboard.tsx
 *
 * Replaces the single "success rate" tile with a four-panel metrics summary:
 *
 *   1. Outcome Mix          — stacked bars of the six outcome classes
 *                             over a selectable 7 / 30 / 90-day window
 *   2. Latency Percentiles  — p50 / p95 / p99 task duration time series
 *                             with a configurable budget line
 *   3. Volume Trend         — tasks/day with a 7-day moving average
 *   4. KB Coverage          — % of today's task signatures with a matching
 *                             KB entry, total entry count, growth sparkline
 *
 * Plus the `Quality & Efficiency` widget, which replaces the bare
 * success-rate tile with four panels:
 *
 *   1. Success Rate         — headline rate + 7-day sparkline
 *   2. Latency by Type      — median and p95 duration per task_type
 *   3. Cost per Success     — tokens / currency per successful task,
 *                             with a 7-day trend line
 *   4. Near-Miss Rate       — share of tasks that needed a retry,
 *                             fallback, blew the latency budget, or hit
 *                             the cost budget, broken down by reason code
 *
 * Backed by `GET /api/metrics/summary?window=7d` returning
 * { outcome_mix, latency_percentiles, volume_series, kb_coverage } and
 * `GET /api/metrics/quality?window=7d` returning
 * { success_rate, latency_by_type, cost_per_success, near_misses, kb_empty }.
 *
 * No charting dependency: all panels are hand-rolled SVG.
 */

import * as React from 'react';

/* ------------------------------------------------------------------ *
 * 1. Domain types
 * ------------------------------------------------------------------ */

export type OutcomeClass =
  | 'success'
  | 'partial'
  | 'retry_exhausted'
  | 'timeout'
  | 'rejected'
  | 'error';

/** Stable stacking order — always rendered in this order. */
export const OUTCOME_CLASSES: readonly OutcomeClass[] = [
  'success',
  'partial',
  'retry_exhausted',
  'timeout',
  'rejected',
  'error',
] as const;

export type OutcomeCounts = Record<OutcomeClass, number>;

export type WindowKey = '7d' | '30d' | '90d';

export const WINDOW_DAYS: Record<WindowKey, number> = {
  '7d': 7,
  '30d': 30,
  '90d': 90,
};

export const WINDOW_OPTIONS: { key: WindowKey; label: string }[] = [
  { key: '7d', label: '7 days' },
  { key: '30d', label: '30 days' },
  { key: '90d', label: '90 days' },
];

/* ------------------------------------------------------------------ *
 * 2. Quality & Efficiency types
 * ------------------------------------------------------------------ */

/** Reason codes that make a task a "near miss" (it finished, but poorly). */
export type NearMissReason =
  | 'retry'
  | 'fallback'
  | 'latency'
  | 'budget';

export const NEAR_MISS_REASONS: readonly NearMissReason[] = [
  'retry',
  'fallback',
  'latency',
  'budget',
] as const;

export const NEAR_MISS_LABELS: Record<NearMissReason, string> = {
  retry: 'Retried',
  fallback: 'Fell back',
  latency: 'Over latency budget',
  budget: 'Over cost budget',
};

export interface LatencyByTypeRow {
  task_type: string;
  p50_ms: number;
  p95_ms: number;
  samples: number;
}

export interface CostPoint {
  /** ISO date, e.g. "2024-05-01". */
  day: string;
  tokens_per_success: number;
  usd_per_success: number;
}

export interface NearMissBreakdown {
  /** Near misses / total tasks, 0..1. */
  rate: number;
  counts: Record<NearMissReason, number>;
}

export interface QualityMetrics {
  success_rate: number;
  /** Last 7 days of success rate, oldest first, each 0..1. */
  success_rate_sparkline: number[];
  latency_by_type: LatencyByTypeRow[];
  cost_per_success: CostPoint[];
  near_misses: NearMissBreakdown;
  /** True when the KB has zero entries — drives the empty state. */
  kb_empty: boolean;
}

/* ------------------------------------------------------------------ *
 * 3. Small helpers
 * ------------------------------------------------------------------ */

const pct = (v: number): string => `${(v * 100).toFixed(1)}%`;

const ms = (v: number): string =>
  v >= 1000 ? `${(v / 1000).toFixed(2)}s` : `${Math.round(v)}ms`;

const money = (v: number): string => `$${v.toFixed(4)}`;

const clamp01 = (v: number): number => (v < 0 ? 0 : v > 1 ? 1 : v);

/**
 * Builds an SVG polyline point string from a series, scaled into a box.
 */
function sparkPoints(
  values: number[],
  width: number,
  height: number,
  max?: number,
): string {
  if (values.length === 0) return '';
  const hi = max ?? Math.max(...values, 1e-9);
  const step = values.length > 1 ? width / (values.length - 1) : width;
  return values
    .map((v, i) => `${(i * step).toFixed(2)},${(height - clamp01(v / hi) * height).toFixed(2)}`)
    .join(' ');
}

/* ------------------------------------------------------------------ *
 * 4. Quality & Efficiency widget
 * ------------------------------------------------------------------ */

export interface QualityEfficiencyProps {
  metrics: QualityMetrics | null;
  /** Where the empty state sends the user. Defaults to `kb seed`. */
  seedCommand?: string;
  onSelect?: (href: string) => void;
}

/**
 * Quality & Efficiency — the replacement for the bare success-rate tile.
 *
 * When the KB is empty there is nothing to summarise, so the widget renders
 * a single "no data yet" panel that points at `kb seed`.
 */
export const QualityEfficiency: React.FC<QualityEfficiencyProps> = ({
  metrics,
  seedCommand = 'kb seed',
  onSelect,
}) => {
  if (metrics === null) {
    return (
      <section className="qe-widget qe-widget--loading" aria-busy="true">
        Loading quality metrics…
      </section>
    );
  }

  if (metrics.kb_empty) {
    return (
      <section className="qe-widget qe-widget--empty" data-state="no-data">
        <h3 className="qe-widget__title">Quality &amp; Efficiency</h3>
        <p className="qe-widget__empty-copy">
          No data yet — the knowledge base is empty, so there are no task
          outcomes to score.
        </p>
        <button
          type="button"
          className="qe-widget__seed"
          onClick={() => onSelect?.(seedCommand)}
        >
          Run <code>{seedCommand}</code>
        </button>
      </section>
    );
  }

  const {
    success_rate,
    success_rate_sparkline,
    latency_by_type,
    cost_per_success,
    near_misses,
  } = metrics;

  const totalNearMisses = NEAR_MISS_REASONS.reduce(
    (acc, r) => acc + near_misses.counts[r],
    0,
  );
