```tsx
import React, { useMemo } from 'react';

/**
 * ExecutionTelemetry
 *
 * Dashboard widget backed by `src/telemetry/metrics.py`, which appends one
 * JSON record per task (`duration_ms`, `tokens`, `category`, `ok`, `kb_entry`)
 * to `data/metrics.jsonl` (append-only, rotated at 10MB).
 *
 * Panels:
 *   1. Success rate over the trailing 30 days, as a sparkline.
 *   2. p50 / p95 latency per task category, as paired bars.
 *   3. Token spend per day, with a 7-day moving average overlay.
 *   4. KB growth curve (cumulative entries) with entries-per-day bars.
 */

export interface SuccessDay {
  /** ISO date, YYYY-MM-DD */
  date: string;
  /** 0..1 */
  successRate: number;
  tasks: number;
}

export interface CategoryLatency {
  category: string;
  p50: number;
  p95: number;
  tasks: number;
}

export interface TokenDay {
  date: string;
  tokens: number;
}

export interface KbDay {
  date: string;
  entries: number;
}

export interface ExecutionTelemetryData {
  /** trailing 30 days, oldest first */
  successSeries: SuccessDay[];
  latencyByCategory: CategoryLatency[];
  /** trailing 30 days, oldest first */
  tokenSeries: TokenDay[];
  /** trailing 30 days, oldest first */
  kbSeries: KbDay[];
}

export interface ExecutionTelemetryProps {
  data: ExecutionTelemetryData;
  /** Moving-average window for the token panel. Defaults to 7. */
  movingAverageWindow?: number;
  onPanelClick?: (
    panel: 'success' | 'latency' | 'tokens' | 'kb',
  ) => void;
}

const SUCCESS_WINDOW_DAYS = 30;
const DEFAULT_MA_WINDOW = 7;

const pct = (v: number, digits = 1) => `${(v * 100).toFixed(digits)}%`;
const ms = (v: number) =>
  v >= 1000 ? `${(v / 1000).toFixed(2)}s` : `${Math.round(v)}ms`;
const compact = (v: number) =>
  v >= 1_000_000
    ? `${(v / 1_000_000).toFixed(1)}M`
    : v >= 1000
      ? `${(v / 1000).toFixed(1)}k`
      : `${Math.round(v)}`;

/** Trailing moving average; the first `window - 1` points are partial-window. */
function movingAverage(values: number[], window: number): number[] {
  if (window <= 1) return values.slice();
  const out: number[] = [];
  let sum = 0;
  for (let i = 0; i < values.length; i++) {
    sum += values[i];
    if (i >= window) sum -= values[i - window];
    out.push(sum / Math.min(i + 1, window));
  }
  return out;
}

function cumulative(values: number[]): number[] {
  let run = 0;
  return values.map((v) => (run += v));
}

function linePath(
  values: number[],
  w: number,
  h: number,
  min: number,
  max: number,
): string {
  const span = Math.max(max - min, 1e-9);
  const x = (i: number) => (values.length < 2 ? 0 : (i / (values.length - 1)) * w);
  const y = (v: number) => h - ((v - min) / span) * h;
  return values
    .map((v, i) => `${i === 0 ? 'M' : 'L'}${x(i).toFixed(1)},${y(v).toFixed(1)}`)
    .join(' ');
}

function Sparkline({
  values,
  width = 240,
  height = 44,
  label,
  min = 0,
  max,
  overlay,
}: {
  values: number[];
  width?: number;
  height?: number;
  label: string;
  min?: number;
  max?: number;
  overlay?: number[];
}) {
  if (values.length < 2) {
    return <div className="et-sparkline et-sparkline--empty">insufficient data</div>;
  }
  const hi = max ?? Math.max(...values);
  const lo = Math.min(min, ...values);
  const overlayPath =
    overlay && overlay.length === values.length
      ? linePath(overlay, width, height, lo, hi)
      : null;

  return (
    <svg
      className="et-sparkline"
      viewBox={`0 0 ${width} ${height}`}
      width={width}
      height={height}
      role="img"
      aria-label={label}
      preserveAspectRatio="none"
    >
      <path
        d={linePath(values, width, height, lo, hi)}
        fill="none"
        stroke="currentColor"
        strokeWidth={1.5}
      />
      {overlayPath && (
        <path
          d={overlayPath}
          fill="none"
          stroke="currentColor"
          strokeWidth={2}
          strokeDasharray="4 3"
          opacity={0.75}
        />
      )}
    </svg>
  );
}

function Panel({
  id,
  title,
  subtitle,
  onClick,
  children,
}: {
  id: 'success' | 'latency' | 'tokens' | 'kb';
  title: string;
  subtitle: string;
  onClick?: (panel: 'success' | 'latency' | 'tokens' | 'kb') => void;
  children: React.ReactNode;
}) {
  return (
    <section
      className="et-panel"
      onClick={onClick ? () => onClick(id) : undefined}
      aria-label={title}
    >
      <header className="et-panel__head">
        <h3>{title}</h3>
        <p>{subtitle}</p>
      </header>
      {children}
    </section>
  );
}

function SuccessRate