```tsx
/**
 * Dashboard widget: "Trend & Drift"
 *
 * Renders three sparklines over a rolling 30-day window:
 *   1. daily task volume
 *   2. p95 task latency
 *   3. cost per task
 * plus a knowledge-hit-rate gauge.
 *
 * Each sparkline carries an automatic anomaly band computed as
 * mean +/- 2 sigma over a trailing 14-day window.
 *
 * Below the charts, a "new task type detected" list surfaces task types
 * that have no matching KB playbook, each with a one-click
 * "Create playbook" action.
 */

import {
  useCallback,
  useMemo,
  useState,
  type FC,
} from 'react';

/* ------------------------------------------------------------------ */
/* Types                                                               */
/* ------------------------------------------------------------------ */

export interface DailyMetricPoint {
  /** ISO date (YYYY-MM-DD) */
  date: string;
  /** Number of tasks executed that day */
  taskVolume: number;
  /** p95 latency in milliseconds */
  p95LatencyMs: number;
  /** Total spend that day, in USD */
  costPerTask: number;
  /** Fraction of tasks resolved against an existing KB playbook, 0..1 */
  knowledgeHitRate: number;
  /** Task types observed that day */
  taskTypes: string[];
}

export interface NewTaskType {
  /** Task type key, e.g. "invoice.reconcile" */
  taskType: string;
  /** Human readable label */
  label: string;
  /** First day this task type was seen */
  firstSeen: string;
  /** Occurrences in the current window */
  occurrences: number;
  /** Playbook id if one has since been created */
  playbookId?: string;
}

export interface TrendAndDriftProps {
  /** 30 days of metrics, oldest first */
  series: DailyMetricPoint[];
  /** Task types with no matching KB playbook */
  unmatchedTaskTypes: NewTaskType[];
  /** Length of the trailing window used for the anomaly band (default 14) */
  anomalyWindowDays?: number;
  /** Multiplier for the anomaly band (default 2 => +/- 2 sigma) */
  sigmaMultiplier?: number;
  /** Called when the user clicks "Create playbook" */
  onCreatePlaybook: (taskType: string) => Promise<void> | void;
  /** Optional title override */
  title?: string;
}

interface Band {
  mean: number;
  sigma: number;
  lower: number;
  upper: number;
  /** Indices (within the 30-day series) that fall outside the band */
  outliers: number[];
}

/* ------------------------------------------------------------------ */
/* Math helpers                                                        */
/* ------------------------------------------------------------------ */

const mean = (xs: number[]): number =>
  xs.reduce((a, b) => a + b, 0) / (xs.length || 1);

const stdDev = (xs: number[]): number => {
  if (xs.length < 2) return 0;
  const m = mean(xs);
  const variance =
    xs.reduce((acc, x) => acc + (x - m) * (x - m), 0) / (xs.length - 1);
  return Math.sqrt(variance);
};

/**
 * Trailing-window anomaly band: mean +/- sigmaMultiplier * sigma,
 * computed over the last `windowDays` observations *up to and including*
 * each index. Indices with fewer than 3 observations are unbounded.
 */
function buildBands(
  values: number[],
  windowDays: number,
  sigmaMultiplier: number,
): Band[] {
  return values.map((_, i) => {
    const start = Math.max(0, i - windowDays + 1);
    const window = values.slice(start, i + 1);
    if (window.length < 3) {
      return {
        mean: values[i],
        sigma: 0,
        lower: values[i],
        upper: values[i],
        outliers: [],
      };
    }
    const m = mean(window);
    const s = stdDev(window);
    const lower = m - sigmaMultiplier * s;
    const upper = m + sigmaMultiplier * s;
    const outliers = values
      .map((v, idx) => ({ v, idx }))
      .filter(({ v }) => v < lower || v > upper)
      .map(({ idx }) => idx);
    return { mean: m, sigma: s, lower, upper, outliers };
  });
}

/* ------------------------------------------------------------------ */
/* Sparkline                                                           */
/* ------------------------------------------------------------------ */

interface SparklineProps {
  label: string;
  values: number[];
  bands: Band[];
  format: (v: number) => string;
  color: string;
}

const Sparkline: FC<SparklineProps> = ({
  label,
  values,
  bands,
  format,
  color,
}) => {
  const W = 320;
  const H = 56;
  const PAD = 2;

  const { min, max } = useMemo(() => {
    const lo = Math.min(...bands.map((b) => b.lower), ...values);
    const hi = Math.max(...bands.map((b) => b.upper), ...values);
    const span = hi - lo || 1;
    return { min: lo - span * 0.05, max: hi + span * 0.05 };
  }, [values, bands]);

  const x = (i: number) =>
    PAD + (i / Math.max(1, values.length - 1)) * (W - PAD * 2);
  const y = (v: number) =>
    H - PAD - ((v - min) / (max - min || 1)) * (H - PAD * 2);

  const linePath = values
    .map((v, i) => `${i === 0 ? 'M' : 'L'}${x(i).toFixed(2)},${y(v).toFixed(2)}`)
    .join(' ');

  const areaPath =
    `M${x(0).toFixed(2)},${H} ` +
    values.map((v, i) => `L${x(i).toFixed(2)},${y(v).toFixed(2)}`).join(' ') +
    ` L${x(values.length - 1).toFixed(2)},${H} Z`;

  const bandPath = bands
    .map((b, i) => `${i === 0 ? 'M' : 'L'}${x(i).toFixed(2)},${y(b.upper).toFixed(2)}`)
    .join(' ') +
    ' ' +
    bands
      .slice()
      .reverse()
      .map((b, i) => `L${x(values.length - 1 - i).toFixed(2)},${y(b.lower).toFixed(2)}`)
      .join(' ') +
    ' Z';

  const last = bands[bands.length - 1];
  const current = values[values.length - 1];

  return (
    <figure className="td-sparkline" aria-label={label}>
      <figcaption>
        <span className="td-sparkline__label">{label}</span>
        <span className="td-sparkline__value">{format(current)}</span>
      </figcaption>
      <svg
        viewBox={`0 0 ${W} ${H}`}
        width="100%"
        height={H}
        role="img"
        preserveAspectRatio="none"
      >
        <path d={bandPath} fill={color} fillOpacity={0.12} />
        <path d={areaPath} fill={color} fillOpacity={0.06} />
        <path d={linePath} fill="none" stroke={color} strokeWidth={1.5} />
        {values.map((v, i) =>
          last.outliers.includes(i) ? (
            <circle
              key={i}
              cx={x(i)}
              cy={y(v)}
              r={2.5}
              fill="#e5484d"
              stroke="#fff"
              strokeWidth={0.75}
            >
              <title>{`Anomaly: ${format(v)} (band ${format(last.lower)}–${format(last.upper)})`}</title>