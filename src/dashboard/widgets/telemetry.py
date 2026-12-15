```tsx
import React, { useMemo } from 'react';

/**
 * TelemetryPanel
 *
 * Replaces the previous single success-rate readout with a four-tile telemetry
 * surface plus a "Signal Health" strip.
 *
 * Tiles:
 *   1. Success rate
 *   2. Latency p50 / p95 / p99 sparkline over the trailing 7 days
 *   3. Token cost per task, with a 7-day trend arrow
 *   4. Tool-retry rate
 *
 * Signal Health strip:
 *   days_since_last_failure, days_since_last_kb_entry, distinct_task_types_seen
 *
 * Amber flag:
 *   The whole panel goes amber when days_since_last_kb_entry > 3, or when the
 *   tool-retry rate exceeds 10% -- including the case where success rate is
 *   a perfect 100% (retries can be entirely invisible to a success-only metric).
 */

export interface LatencyDay {
  /** ISO date, YYYY-MM-DD */
  date: string;
  p50: number;
  p95: number;
  p99: number;
}

export interface TelemetrySnapshot {
  /** 0..1 */
  successRate: number;
  /** trailing 7 days, oldest first */
  latencySeries: LatencyDay[];
  /** 0..1, tokens consumed / tasks completed */
  tokenCostPerTask: number;
  /** token cost per task 7 days ago, used for the trend arrow */
  tokenCostPerTaskPrev: number;
  /** 0..1, retried tool calls / total tool calls */
  toolRetryRate: number;
  daysSinceLastFailure: number | null;
  daysSinceLastKbEntry: number;
  distinctTaskTypesSeen: number;
}

export interface TelemetryPanelProps {
  snapshot: TelemetrySnapshot;
  /** Optional override for the amber thresholds. */
  thresholds?: {
    kbStaleDays?: number;
    retryRateAmber?: number;
  };
  onTileClick?: (tile: 'success' | 'latency' | 'cost' | 'retry') => void;
}

const KB_STALE_DAYS = 3;
const RETRY_RATE_AMBER = 0.1;

const pct = (v: number, digits = 1) => `${(v * 100).toFixed(digits)}%`;
const ms = (v: number) =>
  v >= 1000 ? `${(v / 1000).toFixed(2)}s` : `${Math.round(v)}ms`;

function amberReasons(
  snapshot: TelemetrySnapshot,
  kbStaleDays: number,
  retryAmber: number,
): string[] {
  const reasons: string[] = [];
  if (snapshot.daysSinceLastKbEntry > kbStaleDays) {
    reasons.push(
      `no KB entry for ${snapshot.daysSinceLastKbEntry}d (>${kbStaleDays}d)`,
    );
  }
  if (snapshot.toolRetryRate > retryAmber) {
    reasons.push(
      `tool-retry rate ${pct(snapshot.toolRetryRate)} exceeds ${pct(retryAmber, 0)}`,
    );
  }
  return reasons;
}

function Sparkline({ series }: { series: LatencyDay[] }) {
  const W = 220;
  const H = 44;
  const paths = useMemo(() => {
    if (series.length < 2) return null;
    const max = Math.max(...series.flatMap((d) => [d.p50, d.p95, d.p99]));
    const min = 0;
    const span = Math.max(max - min, 1);
    const x = (i: number) => (i / (series.length - 1)) * W;
    const y = (v: number) => H - ((v - min) / span) * H;
    const line = (key: 'p50' | 'p95' | 'p99') =>
      series.map((d, i) => `${i === 0 ? 'M' : 'L'}${x(i).toFixed(1)},${y(d[key]).toFixed(1)}`).join(' ');
    return { p50: line('p50'), p95: line('p95'), p99: line('p99') };
  }, [series]);

  if (!paths) {
    return <div className="tp-sparkline tp-sparkline--empty">insufficient data</div>;
  }

  return (
    <svg
      className="tp-sparkline"
      viewBox={`0 0 ${W} ${H}`}
      width={W}
      height={H}
      role="img"
      aria-label="Latency p50, p95 and p99 over the last 7 days"
    >
      <path d={paths.p99} fill="none" stroke="currentColor" strokeWidth={1} opacity={0.45} />
      <path d={paths.p95} fill="none" stroke="currentColor" strokeWidth={1.25} opacity={0.7} />
      <path d={paths.p50} fill="none" stroke="currentColor" strokeWidth={1.75} />
    </svg>
  );
}

function TrendArrow({ delta }: { delta: number }) {
  if (Math.abs(delta) < 0.005) {
    return <span className="tp-trend tp-trend--flat" aria-label="flat">→</span>;
  }
  const up = delta > 0;
  return (
    <span
      className={`tp-trend ${up ? 'tp-trend--up' : 'tp-trend--down'}`}
      aria-label={up ? 'rising' : 'falling'}
    >
      {up ? '↑' : '↓'} {pct(Math.abs(delta), 0)}
    </span>
  );
}

export function TelemetryPanel({
  snapshot,
  thresholds,
  onTileClick,
}: TelemetryPanelProps) {
  const kbStaleDays = thresholds?.kbStaleDays ?? KB_STALE_DAYS;
  const retryAmber = thresholds?.retryRateAmber ?? RETRY_RATE_AMBER;

  const reasons = amberReasons(snapshot, kbStaleDays, retryAmber);
  const amber = reasons.length > 0;

  const costDelta =
    snapshot.tokenCostPerTaskPrev > 0
      ? (snapshot.tokenCostPerTask - snapshot.tokenCostPerTaskPrev) /
        snapshot.tokenCostPerTaskPrev
      : 0;

  const last = snapshot.latencySeries[snapshot.latencySeries.length - 1];

  return (
    <section
      className={`tp ${amber ? 'tp--amber' : 'tp--ok'}`}
      aria-label="Telemetry panel"
    >
      <div className="tp-tiles">
        <button
          type="button"
          className="tp-tile"
          onClick={() => onTileClick?.('success')}
        >
          <span className="tp-tile__label">Success rate</span>
          <span className="tp-tile__value">{pct(snapshot.successRate, 1)}</span>
        </button>

        <button
          type="button"
          className="tp-tile tp-tile--wide"
          onClick={() => onTileClick?.('latency')}
