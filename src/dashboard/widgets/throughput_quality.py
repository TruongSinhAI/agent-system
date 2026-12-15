```tsx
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
 * Backed by `GET /api/metrics/summary?window=7d` returning
 * { outcome_mix, latency_percentiles, volume_series, kb_coverage }.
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
  { key: '90d', label: '90