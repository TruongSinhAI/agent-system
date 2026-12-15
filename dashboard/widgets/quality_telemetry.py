```tsx
/**
 * Quality & Latency Dashboard Widget
 * ---------------------------------
 * Goes beyond the binary success flag on task execution. Four panels:
 *   1. p50 / p95 / p99 task duration histogram, bucketed per task_type
 *   2. Token-cost-per-task trend line
 *   3. Retry / repair count distribution (tasks that only succeeded on attempt N)
 *   4. "Silent failure" watchlist — tasks that returned success but scored
 *      below the verification threshold
 *
 * Every panel carries a 7-day sparkline so regressions are visible before
 * they become failures.
 */

import React, { useMemo } from 'react';

/* ------------------------------------------------------------------ */
/* Types                                                               */
/* ------------------------------------------------------------------ */

export type TaskType =
  | 'extraction'
  | 'summarization'
  | 'code_generation'
  | 'classification'
  | 'retrieval'
  | 'verification'
  | string;

export interface TaskRecord {
  task_id: string;
  task_type: TaskType;
  started_at: string; // ISO-8601
  duration_ms: number;
  attempts: number; // 1 == first attempt succeeded
  repairs: number; // repair loops before success
  tokens_in: number;
  tokens_out: number;
  cost_usd: number;
  succeeded: boolean;
  verification_score: number; // 0..1
}

export interface QualityLatencyProps {
  tasks: TaskRecord[];
  /** Tasks scoring below this are added to the silent-failure watchlist. */
  verificationThreshold?: number;
  /** Number of sparkline days. Defaults to 7. */
  sparklineDays?: number;
  /** Panel visibility toggles. */
  panels?: {
    latencyHistogram?: boolean;
    tokenCostTrend?: boolean;
    retryDistribution?: boolean;
    silentFailures?: boolean;
  };
  onInspectTask?: (taskId: string) => void;
}

interface DayBucket {
  day: string; // YYYY-MM-DD
  values: number[];
}

/* ------------------------------------------------------------------ */
/* Helpers                                                             */
/* ------------------------------------------------------------------ */

const DEFAULT_THRESHOLD = 0.75;
const SPARKLINE_DAYS = 7;

const dayKey = (iso: string): string => iso.slice(0, 10);

const lastNDays = (n: number): string[] => {
  const out: string[] = [];
  const now = new Date();
  for (let i = n - 1; i >= 0; i--) {
    const d = new Date(now.getTime() - i * 86_400_000);
    out.push(d.toISOString().slice(0, 10));
  }
  return out;
};

const quantile = (sorted: number[], q: number): number => {
  if (sorted.length === 0) return 0;
  const pos = (sorted.length - 1) * q;
  const lo = Math.floor(pos);
  const hi = Math.ceil(pos);
  if (lo === hi) return sorted[lo];
  return sorted[lo] + (sorted[hi] - sorted[lo]) * (pos - lo);
};

const median = (xs: number[]): number => quantile([...xs].sort((a, b) => a - b), 0.5);

/** Log-scale histogram buckets, 50ms .. 60s. */
const BUCKET_EDGES = [50, 100, 250, 500, 1000, 2500, 5000, 10000, 30000, 60000];

const bucketIndex = (ms: number): number => {
  for (let i = 0; i < BUCKET_EDGES.length; i++) {
    if (ms <= BUCKET_EDGES[i]) return i;
  }
  return BUCKET_EDGES.length; // overflow
};

const bucketLabel = (i: number): string => {
  if (i >= BUCKET_EDGES.length) return '60s+';
  const lo = i === 0 ? 0 : BUCKET_EDGES[i - 1];
  return `${lo}–${BUCKET_EDGES[i]}ms`;
};

/* ------------------------------------------------------------------ */
/* Sparkline                                                           */
/* ------------------------------------------------------------------ */

const Sparkline: React.FC<{ values: number[]; width?: number; height?: number; stroke?: string }> = ({
  values,
  width = 120,
  height = 24,
  stroke = '#4c8bf5',
}) => {
  const path = useMemo(() => {
    if (values.length < 2) return '';
    const max = Math.max(...values);
    const min = Math.min(...values);
    const span = max - min || 1;
    return values
      .map((v, i) => {
        const x = (i / (values.length - 1)) * width;
        const y = height - ((v - min) / span) * (height - 2) - 1;
        return `${i === 0 ? 'M' : 'L'}${x.toFixed(1)},${y.toFixed(1)}`;
      })
      .join(' ');
  }, [values, width, height]);

  const delta =
    values.length >= 2 && values[0] !== 0
      ? ((values[values.length - 1] - values[0]) / Math.abs(values[0])) * 100
      : 0;

  return (
    <svg width={width} height={height} role="img" aria-label="7-day trend">
      <path d={path} fill="none" stroke={stroke} strokeWidth={1.5} />
      <title>{`7-day delta: ${delta >= 0 ? '+' : ''}${delta.toFixed(1)}%`}</title>
    </svg>
  );
};

/* ------------------------------------------------------------------ */
/* Panel shell                                                         */
/* ------------------------------------------------------------------ */

const Panel: React.FC<{
  title: string;
  subtitle?: string;
  sparkValues: number[];
  sparkStroke?: string;
  children: React.ReactNode;
}> = ({ title, subtitle, sparkValues, sparkStroke, children }) => (
  <section className="ql-panel" style={{ border: '1px solid #e2e2e2', borderRadius: 6, padding: 12 }}>
    <header style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'baseline' }}>
      <div>
        <h3 style={{ margin: 0, fontSize: 14 }}>{title}</h3>
        {subtitle && <p style={{ margin: 0, fontSize: 11, color: '#666' }}>{subtitle}</p>}
      </div>
      <Sparkline values={sparkValues} stroke={sparkStroke} />
    </header>
    <div style={{ marginTop: 8 }}>{children}</div>
  </section>
);

/* ------------------------------------------------------------------ */
/* Widget                                                              */
/* ------------------------------------------------------------------ */

const QualityLatencyDashboard: React.FC<QualityLatencyProps> = ({
  tasks,
  verificationThreshold = DEFAULT_THRESHOLD,
  sparklineDays = SPARKLINE_DAYS,
  panels = {},
  onInspectTask,
}) => {
  const days = useMemo(() => lastNDays(sparklineDays), [sparklineDays]);

  const byDay = useMemo(() => {
    const map = new Map<string, TaskRecord[]>();
    for (const d of days) map.set(d, []);
    for (const t of tasks) {
      const k = dayKey(t.started_at);
      if (map.has(k)) map.get(k)!.push(t);
    }
    return map;
  }, [tasks, days]);

  /* ---- Panel 1: latency histogram per task_type ------------------- */
  const histogram = useMemo(() => {
    const types = Array.from(new Set(tasks.map((t) => t.task_type))).sort();
    return types.map((type) => {
      const rows = tasks.filter((t) => t.task_type === type);
      const counts = new Array(BUCKET_EDGES.length + 1).fill(0);
      for (const r of rows) counts[bucketIndex(r.duration_ms)]++;
     