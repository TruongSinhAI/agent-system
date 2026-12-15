```ts
/**
 * Dashboard widgets.
 *
 * Added:
 *  1. ThroughputLatencyWidget  — 7-day task count line overlaid with p95 latency, drift highlighted.
 *  2. KnowledgeGrowthCurveWidget — KB entry count + promotion count over time, with a target slope.
 *  3. TaskTypeMixWidget — stacked bar of task categories with per-category success / latency / cost,
 *                        sortable by any metric.
 */

export type WidgetId =
  | 'throughput_latency'
  | 'knowledge_growth_curve'
  | 'task_type_mix';

export interface Widget {
  id: WidgetId;
  title: string;
  subtitle: string;
  span: { cols: 1 | 2 | 3; rows: 1 | 2 };
  refreshMs: number;
  render(spec: WidgetSpec): RenderResult;
}

export interface WidgetSpec {
  range: { from: string; to: string };
  tz?: string;
  filters?: Record<string, string | string[]>;
}

export interface RenderResult {
  kind: 'line' | 'dual-axis-line' | 'stacked-bar';
  series: Series[];
  axes: Axis[];
  annotations?: Annotation[];
  table?: TableBlock;
  warnings?: string[];
}

export interface Series {
  key: string;
  label: string;
  metric: string;
  axis: string;
  color?: string;
  points: Point[];
  highlight?: Point[];
}

export interface Point {
  x: string; // ISO date or category label
  y: number | null;
}

export interface Axis {
  id: string;
  position: 'left' | 'right';
  label: string;
  format: string;
  min?: number;
  max?: number;
}

export interface Annotation {
  at: string;
  kind: 'band' | 'line' | 'marker';
  label: string;
  value?: number;
}

export interface TableBlock {
  columns: Column[];
  rows: Row[];
  sortBy: string;
  sortDir: 'asc' | 'desc';
}

export interface Column {
  key: string;
  label: string;
  format: string;
  sortable: boolean;
}

export type Row = Record<string, string | number | null>;

/* ------------------------------------------------------------------ */
/* helpers                                                             */
/* ------------------------------------------------------------------ */

const DAY = 86_400_000;

function lastNDays(n: number, to: string): string[] {
  const end = new Date(to).getTime();
  return Array.from({ length: n }, (_, i) =>
    new Date(end - (n - 1 - i) * DAY).toISOString().slice(0, 10),
  );
}

function pct(values: number[], p: number): number | null {
  if (!values.length) return null;
  const s = [...values].sort((a, b) => a - b);
  const idx = Math.min(s.length - 1, Math.ceil((p / 100) * s.length) - 1);
  return s[Math.max(0, idx)];
}

function mean(values: number[]): number | null {
  if (!values.length) return null;
  return values.reduce((a, b) => a + b, 0) / values.length;
}

/** Least-squares slope, units per day. */
function slope(points: { x: number; y: number }[]): number | null {
  const n = points.length;
  if (n < 2) return null;
  const mx = mean(points.map((p) => p.x))!;
  const my = mean(points.map((p) => p.y))!;
  let num = 0;
  let den = 0;
  for (const p of points) {
    num += (p.x - mx) * (p.y - my);
    den += (p.x - mx) ** 2;
  }
  return den === 0 ? null : num / den;
}

/* ------------------------------------------------------------------ */
/* 1. Throughput & Latency                                             */
/* ------------------------------------------------------------------ */

export interface ThroughputLatencyInput {
  /** ISO date -> task count for that day. */
  taskCountByDay: Record<string, number>;
  /** ISO date -> observed latency samples (ms) for that day. */
  latencySamplesByDay: Record<string, number[]>;
  /** Baseline p95 (ms) established before the window; drift is measured against it. */
  baselineP95Ms: number;
  /** Relative drift above baseline that counts as a highlight, e.g. 0.15 = +15%. */
  driftThreshold?: number;
}

export const THROUGHPUT_LATENCY_DRIFT_THRESHOLD = 0.15;

export function renderThroughputLatency(
  input: ThroughputLatencyInput,
  spec: WidgetSpec,
): RenderResult {
  const days = lastNDays(7, spec.range.to);
  const threshold = input.driftThreshold ?? THROUGHPUT_LATENCY_DRIFT_THRESHOLD;

  const counts = days.map((d) => ({ x: d, y: input.taskCountByDay[d] ?? null }));
  const p95 = days.map((d) => ({
    x: d,
    y: pct(input.latencySamplesByDay[d] ?? [], 95),
  }));

  const highlight = p95
    .filter((p) => p.y !== null && p.y > input.baselineP95Ms * (1 + threshold))
    .map((p) => ({ ...p }));

  const p95Values = p95.map((p) => p.y).filter((v): v is number => v !== null);

  return {
    kind: 'dual-axis-line',
    series: [
      {
        key: 'tasks',
        label: 'Tasks completed',
        metric: 'task_count',
        axis: 'left',
        color: '#3b82f6',
        points: counts,
      },
      {
        key: 'p95_latency',
        label: 'p95 latency',
        metric: 'latency_p95_ms',
        axis: 'right',
        color: '#f59e0b',
        points: p95,
        highlight,
      },
    ],
    axes: [
      { id: 'left', position: 'left', label: 'Tasks / day', format: 'int' },
      {
        id: 'right',
        position: 'right',
        label: 'p95 latency (ms)',
        format: 'ms',
        min: 0,
        max: p95Values.length ? Math.max(...p95Values) * 1.1 : undefined,
      },
    ],
    annotations: [
      {
        at: days[0],
        kind: 'line',
        label: `baseline p95 ${input.baselineP95Ms} ms`,
        value: input.baselineP95Ms,
      },
    ],
    warnings: highlight.length
      ? [`${highlight.length} of