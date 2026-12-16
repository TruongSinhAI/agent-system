```tsx
/**
 * Dashboard widgets: knowledge growth, near-miss heatmap, top consolidated patterns.
 *
 * All three widgets read from a single shared data source — the same snapshot
 * producer that backs `cli/health` — so the dashboard and the CLI can never
 * disagree. See `useHealthSnapshot` below.
 */

import { useEffect, useMemo, useRef, useState } from 'react';

/* ------------------------------------------------------------------ */
/* Shared data source (identical to `cli/health`)                      */
/* ------------------------------------------------------------------ */

export interface HealthSnapshot {
  /** ISO timestamp the snapshot was captured. */
  capturedAt: string;
  /** Per-day knowledge base rollups, oldest first, up to 30 entries. */
  knowledge: Array<{
    date: string; // YYYY-MM-DD
    entries: number; // KB entries added that day
    consolidations: number; // consolidation runs that day
  }>;
  /** Near-miss events: a retry or a fallback that did not become a failure. */
  nearMisses: Array<{
    at: string; // ISO timestamp
    kind: 'retry' | 'fallback';
    hour: number; // 0-23, local hour of `at`
    weekday: number; // 0=Sun .. 6=Sat
  }>;
  /** Consolidated task patterns. */
  patterns: Array<{
    id: string;
    label: string;
    occurrences: number;
    totalDurationMs: number;
  }>;
}

export interface HealthSnapshotOptions {
  /** Poll interval in ms. Defaults to 30s, same as `cli/health --watch`. */
  intervalMs?: number;
  /** Optional override of the snapshot producer (used by tests / SSR). */
  fetcher?: () => Promise<HealthSnapshot>;
}

const DEFAULT_INTERVAL_MS = 30_000;

/**
 * Single source of truth for every widget on the dashboard.
 * `cli/health` calls the exact same producer; keep them in sync.
 */
export async function loadHealthSnapshot(): Promise<HealthSnapshot> {
  const res = await fetch('/api/health/snapshot', { cache: 'no-store' });
  if (!res.ok) throw new Error(`health snapshot failed: ${res.status}`);
  return (await res.json()) as HealthSnapshot;
}

export function useHealthSnapshot(opts: HealthSnapshotOptions = {}): {
  snapshot: HealthSnapshot | null;
  error: Error | null;
  loading: boolean;
  refresh: () => void;
} {
  const { intervalMs = DEFAULT_INTERVAL_MS, fetcher = loadHealthSnapshot } = opts;
  const [snapshot, setSnapshot] = useState<HealthSnapshot | null>(null);
  const [error, setError] = useState<Error | null>(null);
  const [loading, setLoading] = useState(true);
  const [nonce, setNonce] = useState(0);
  const mounted = useRef(true);

  useEffect(() => {
    mounted.current = true;
    let timer: ReturnType<typeof setInterval> | undefined;

    const run = async () => {
      try {
        const next = await fetcher();
        if (!mounted.current) return;
        setSnapshot(next);
        setError(null);
      } catch (err) {
        if (!mounted.current) return;
        setError(err instanceof Error ? err : new Error(String(err)));
      } finally {
        if (mounted.current) setLoading(false);
      }
    };

    void run();
    timer = setInterval(run, intervalMs);
    return () => {
      mounted.current = false;
      if (timer) clearInterval(timer);
    };
  }, [fetcher, intervalMs, nonce]);

  return { snapshot, error, loading, refresh: () => setNonce((n) => n + 1) };
}

/* ------------------------------------------------------------------ */
/* (1) KnowledgeGrowthSparkline                                        */
/* ------------------------------------------------------------------ */

export interface KnowledgeGrowthSparklineProps {
  snapshot: HealthSnapshot | null;
  /** Window in days. Defaults to 30. */
  days?: number;
  width?: number;
  height?: number;
}

/**
 * Cumulative KB entries and consolidation count over the trailing N days.
 * Two overlaid series: filled area = cumulative entries, line = cumulative
 * consolidations.
 */
export function KnowledgeGrowthSparkline({
  snapshot,
  days = 30,
  width = 320,
  height = 64,
}: KnowledgeGrowthSparklineProps) {
  const series = useMemo(() => {
    if (!snapshot) return { entries: [] as number[], consolidations: [] as number[], labels: [] as string[] };
    const slice = snapshot.knowledge.slice(-days);
    let e = 0;
    let c = 0;
    const entries: number[] = [];
    const consolidations: number[] = [];
    const labels: string[] = [];
    for (const day of slice) {
      e += day.entries;
      c += day.consolidations;
      entries.push(e);
      consolidations.push(c);
      labels.push(day.date);
    }
    return { entries, consolidations, labels };
  }, [snapshot, days]);

  if (!snapshot || series.entries.length === 0) {
    return <SparklineFrame width={width} height={height} label="No knowledge data yet" />;
  }

  const pad = 2;
  const x = (i: number) =>
    pad + (i / Math.max(1, series.entries.length - 1)) * (width - pad * 2);
  const scaleY = (max: number) => (v: number) =>
    height - pad - (max === 0 ? 0 : (v / max) * (height - pad * 2));

  const maxEntries = Math.max(...series.entries);
  const maxCons = Math.max(...series.consolidations);
  const yE = scaleY(maxEntries);
  const yC = scaleY(maxCons);

  const areaPath =
    `M ${x(0)} ${height - pad} ` +
    series.entries.map((v, i) => `L ${x(i)} ${yE(v)}`).join(' ') +
    ` L ${x(series.entries.length - 1)} ${height - pad} Z`;
  const linePath = series.consolidations
    .map((v, i) => `${i === 0 ? 'M' : 'L'} ${x(i)} ${yC(v)}`)
    .join(' ');

  return (
    <figure
      data-widget="knowledge-growth-sparkline"
      style={{ margin: 0 }}
      aria-label={`Cumulative KB entries ${maxEntries}, consolidations ${maxCons} over ${days} days`}
    >
      <svg width={width} height={height} role="img">
        <path d={areaPath} fill="currentColor" opacity={0.18} />
        <path
          d={series.entries.map((v, i) => `${i === 0 ? 'M' : 'L'} ${x(i)} ${yE(v)}`).join(' ')}
          fill="none"
          stroke="currentColor"
          strokeWidth={1.5}
        />
        <path d={linePath} fill="none" stroke="currentColor" strokeWidth={1.5} strokeDasharray="3 2" />
      </svg>
      <figcaption style={{ fontSize: 11, opacity: 0.7 }}>
        {maxEntries} entries · {maxCons} consolidations · {days}d
      </figcaption>
    </figure>
  );
}

function SparklineFrame({ width, height, label }: { width: number; height: number; label: string }) {
  return (
    <svg width={width} height={height} role="img" aria-label={label}>
      <rect x={0} y={0} width={width} height={height} fill="none" stroke="currentColor" strokeDasharray="2 3" opacity={