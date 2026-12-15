```tsx
// PerformanceBreakdown.tsx
//
// Replaces the single global success-rate number with a segmented dashboard:
//   (a) success rate by task_type
//   (b) p50/p95/p99 latency per task_type + 7-day trend sparkline
//   (c) silent-degradation panel: p95 latency +>30% WoW, or retry rate >5% WoW
//   (d) no-signal badge when 7-day volume for a task_type < 20

import React, { useMemo, useState } from "react";

export type TaskType = string;

export interface TaskTypeMetrics {
  task_type: TaskType;
  volume_7d: number;
  success_count_7d: number;
  retry_count_7d: number;
  latency_p50_ms: number;
  latency_p95_ms: number;
  latency_p99_ms: number;
  /** Oldest -> newest, one entry per day, 7 entries. */
  latency_p95_trend_7d: number[];
  success_rate_prev_7d: number | null;
  retry_rate_prev_7d: number | null;
  latency_p95_prev_7d: number | null;
}

export interface PerformanceBreakdownProps {
  metrics: TaskTypeMetrics[];
  /** Volume below which a task_type is considered to have no signal. */
  noSignalThreshold?: number;
  /** Relative p95 increase that counts as silent degradation. */
  p95RegressionThreshold?: number;
  /** Absolute retry rate that counts as silent degradation. */
  retryRateThreshold?: number;
  onSelectTaskType?: (taskType: TaskType) => void;
}

const DEFAULT_NO_SIGNAL_THRESHOLD = 20;
const DEFAULT_P95_REGRESSION_THRESHOLD = 0.3;
const DEFAULT_RETRY_RATE_THRESHOLD = 0.05;

const pct = (n: number) => `${(n * 100).toFixed(1)}%`;
const ms = (n: number) => `${Math.round(n)}ms`;
const signedPct = (n: number) => `${n >= 0 ? "+" : ""}${(n * 100).toFixed(1)}%`;

function safeRate(num: number, den: number): number | null {
  return den > 0 ? num / den : null;
}

function relativeChange(current: number, previous: number | null): number | null {
  if (previous === null || previous === 0) return null;
  return (current - previous) / previous;
}

interface SparklineProps {
  values: number[];
  width?: number;
  height?: number;
}

function Sparkline({ values, width = 96, height = 24 }: SparklineProps) {
  if (values.length < 2) {
    return <span className="perf-sparkline perf-sparkline--empty">no trend</span>;
  }
  const min = Math.min(...values);
  const max = Math.max(...values);
  const span = max - min || 1;
  const step = width / (values.length - 1);
  const points = values
    .map((v, i) => {
      const x = i * step;
      const y = height - ((v - min) / span) * height;
      return `${x.toFixed(2)},${y.toFixed(2)}`;
    })
    .join(" ");
  return (
    <svg
      className="perf-sparkline"
      width={width}
      height={height}
      viewBox={`0 0 ${width} ${height}`}
      role="img"
      aria-label={`p95 latency trend over ${values.length} days`}
    >
      <polyline points={points} fill="none" stroke="currentColor" strokeWidth="1.5" />
    </svg>
  );
}

export function PerformanceBreakdown({
  metrics,
  noSignalThreshold = DEFAULT_NO_SIGNAL_THRESHOLD,
  p95RegressionThreshold = DEFAULT_P95_REGRESSION_THRESHOLD,
  retryRateThreshold = DEFAULT_RETRY_RATE_THRESHOLD,
  onSelectTaskType,
}: PerformanceBreakdownProps) {
  const [showDegradedOnly, setShowDegradedOnly] = useState(false);

  const rows = useMemo(() => {
    return metrics.map((m) => {
      const successRate = safeRate(m.success_count_7d, m.volume_7d);
      const retryRate = safeRate(m.retry_count_7d, m.volume_7d);
      const p95Change = relativeChange(m.latency_p95_ms, m.latency_p95_prev_7d);
      const retryChange =
        retryRate !== null && m.retry_rate_prev_7d !== null
          ? retryRate - m.retry_rate_prev_7d
          : null;

      const noSignal = m.volume_7d < noSignalThreshold;
      const flags: string[] = [];
      if (
        !noSignal &&
        p95Change !== null &&
        p95Change > p95RegressionThreshold
      ) {
        flags.push(`p95 ${signedPct(p95Change)} WoW`);
      }
      if (!noSignal && retryRate !== null && retryRate > retryRateThreshold) {
        flags.push(`retry ${pct(retryRate)} WoW`);
      }

      return {
        ...m,
        successRate,
        retryRate,
        p95Change,
        retryChange,
        noSignal,
        degraded: flags.length > 0,
        flags,
      };
    });
  }, [metrics, noSignalThreshold, p95RegressionThreshold, retryRateThreshold]);

  const degradedRows = rows.filter((r) => r.degraded);
  const visibleRows = showDegradedOnly ? degradedRows : rows;

  return (
    <section className="perf-breakdown" aria-label="Performance Breakdown">
      <header className="perf-breakdown__header">
        <h2>Performance Breakdown</h2>
        <label>
          <input
            type="checkbox"
            checked={showDegradedOnly}
            onChange={(e) => setShowDegradedOnly(e.target.checked)}
          />
          Degraded only ({degradedRows.length})
        </label>
      </header>

      {degradedRows.length > 0 && (
        <div className="perf-breakdown__degradation" role="alert">
          <h3>Silent degradation</h3>
          <ul>
            {degradedRows.map((r) => (
              <li key={r.task_type}>
                <strong>{r.task_type}</strong> — {r.flags.join(", ")}
              </li>
            ))}
          </ul>
        </div>
      )}

      <table className="perf-breakdown__table">
        <thead>
          <tr>
            <th>task_type</th>
            <th>success rate</th>
            <th>p50</th>
            <th>p95</th>
            <th>p99</th>
            <th>p95 trend (7d)</th>
            <th>volume (7d)</th>
          </tr>
        </thead>
        <tbody>
          {visibleRows.map((r) => (
            <tr
              key={r.task_type}
              className={r.degraded ? "is-degraded" : undefined}
              onClick={() => onSelectTaskType?.(r.task_type)}
            >
              <td>
                {r.task_type}
                {r.noSignal && (
                  <span
                    className="perf-breakdown__badge"
                    title={`Only ${r.volume_7d} tasks in 7 days (threshold ${noSignalThreshold})`}
                  >
                    no signal
                  </span>
                )}
              </td>
              <td>
                {r.noSignal || r.successRate === null
                  ? "—"
                  : pct(r.successRate)}
              </td>
              <td>{r.noSignal ? "—" : ms(r.latency_p50_ms)}</td>
              <td>
                {r.noSignal ? "—" : ms(r.latency_p95_ms)}
                {r.p95Change !== null && !r.noSignal && (
                  <span className="perf-breakdown__delta">
                    {" "}
                    {signedPct(r.p95