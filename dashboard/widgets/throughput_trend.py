```tsx
import { useEffect, useMemo, useRef, useState } from "react";

/**
 * OpsHealthWidget
 * ---------------
 * A single dashboard widget that renders:
 *  - a 30-day sparkline of tasks/day (bars)
 *  - an overlay of p95 latency (line, right axis)
 *  - an overlay of retry rate (line, right axis, %)
 *  - a threshold alert when daily volume drops >40% vs the trailing 7-day mean
 *  - a threshold alert when retry rate exceeds 5%
 *  - a "knowledge growth" counter (net new knowledge entries, 30d)
 */

export interface DayPoint {
  /** ISO date (YYYY-MM-DD) */
  date: string;
  /** tasks completed/attempted that day */
  tasks: number;
  /** p95 latency in milliseconds for that day */
  p95LatencyMs: number;
  /** retry rate for that day, 0..1 (e.g. 0.052 === 5.2%) */
  retryRate: number;
  /** net new knowledge entries captured that day */
  knowledgeAdded: number;
}

export interface OpsHealthWidgetProps {
  series: DayPoint[];
  /** number of trailing days used for the baseline mean (default 7) */
  baselineWindow?: number;
  /** relative drop vs baseline that triggers the volume alert (default 0.40) */
  volumeDropThreshold?: number;
  /** retry rate that triggers the retry alert (default 0.05) */
  retryRateThreshold?: number;
  /** optional knowledge counter baseline, for "growth since" reporting */
  knowledgeBaseline?: number;
  onAlert?: (alert: WidgetAlert) => void;
  width?: number;
  height?: number;
}

export interface WidgetAlert {
  kind: "volume-drop" | "retry-rate";
  severity: "warn" | "critical";
  message: string;
  date: string;
  value: number;
  threshold: number;
}

const DEFAULTS = {
  baselineWindow: 7,
  volumeDropThreshold: 0.4,
  retryRateThreshold: 0.05,
  width: 720,
  height: 180,
};

/* ---------------------------------- math --------------------------------- */

const mean = (xs: number[]) => (xs.length ? xs.reduce((a, b) => a + b, 0) / xs.length : 0);

const clamp = (v: number, lo: number, hi: number) => Math.min(hi, Math.max(lo, v));

/** Trailing baseline mean of tasks/day, excluding the day being tested. */
function baselineMean(tasks: number[], i: number, window: number): number {
  const start = Math.max(0, i - window);
  const slice = tasks.slice(start, i);
  return slice.length ? mean(slice) : mean(tasks.slice(0, i + 1));
}

function evaluate(series: DayPoint[], volumeDropThreshold: number, retryRateThreshold: number, baselineWindow: number): WidgetAlert[] {
  const tasks = series.map((d) => d.tasks);
  const alerts: WidgetAlert[] = [];

  series.forEach((d, i) => {
    const base = baselineMean(tasks, i, baselineWindow);
    if (base > 0) {
      const drop = (base - d.tasks) / base;
      if (drop > volumeDropThreshold) {
        alerts.push({
          kind: "volume-drop",
          severity: drop > volumeDropThreshold * 2 ? "critical" : "warn",
          message: `Volume down ${(drop * 100).toFixed(0)}% vs ${baselineWindow}-day mean (${d.tasks} vs ${base.toFixed(0)}/day)`,
          date: d.date,
          value: drop,
          threshold: volumeDropThreshold,
        });
      }
    }
    if (d.retryRate > retryRateThreshold) {
      alerts.push({
        kind: "retry-rate",
        severity: d.retryRate > retryRateThreshold * 2 ? "critical" : "warn",
        message: `Retry rate ${(d.retryRate * 100).toFixed(1)}% exceeds ${(retryRateThreshold * 100).toFixed(0)}% ceiling`,
        date: d.date,
        value: d.retryRate,
        threshold: retryRateThreshold,
      });
    }
  });

  return alerts;
}

/* -------------------------------- rendering ------------------------------ */

function polyline(values: number[], w: number, h: number, max: number, pad: number) {
  if (!values.length || max <= 0) return "";
  const step = values.length > 1 ? w / (values.length - 1) : 0;
  return values
    .map((v, i) => `${(i * step).toFixed(2)},${(h - pad - (clamp(v, 0, max) / max) * (h - pad * 2)).toFixed(2)}`)
    .join(" ");
}

export function OpsHealthWidget({
  series,
  baselineWindow = DEFAULTS.baselineWindow,
  volumeDropThreshold = DEFAULTS.volumeDropThreshold,
  retryRateThreshold = DEFAULTS.retryRateThreshold,
  knowledgeBaseline,
  onAlert,
  width = DEFAULTS.width,
  height = DEFAULTS.height,
}: OpsHealthWidgetProps) {
  const [hover, setHover] = useState<number | null>(null);
  const lastAlertKey = useRef<string>("");

  const data = useMemo(() => series.slice(-30), [series]);

  const alerts = useMemo(
    () => evaluate(data, volumeDropThreshold, retryRateThreshold, baselineWindow),
    [data, volumeDropThreshold, retryRateThreshold, baselineWindow]
  );

  useEffect(() => {
    const key = alerts.map((a) => `${a.kind}:${a.date}`).join("|");
    if (key !== lastAlertKey.current) {
      lastAlertKey.current = key;
      alerts.forEach((a) => onAlert?.(a));
    }
  }, [alerts, onAlert]);

  const stats = useMemo(() => {
    const tasks = data.map((d) => d.tasks);
    const knowledgeGrowth = data.reduce((acc, d) => acc + d.knowledgeAdded, 0);
    const latest = data[data.length - 1];
    const base = tasks.length > baselineWindow ? baselineMean(tasks, tasks.length, baselineWindow) : mean(tasks);
    const latestDrop = latest && base > 0 ? (base - latest.tasks) / base : 0;
    return {
      tasksToday: latest?.tasks ?? 0,
      p95: latest?.p95LatencyMs ?? 0,
      retry: latest?.retryRate ?? 0,
      knowledgeGrowth,
      knowledgeTotal: knowledgeBaseline != null ? knowledgeBaseline + knowledgeGrowth : undefined,
      latestDrop,
    };
  }, [data, baselineWindow, knowledgeBaseline]);

  const pad = 14;
  const maxTasks = Math.max(1, ...data.map((d) => d.tasks));
  const maxLatency = Math.max(1, ...data.map((d) => d.p95LatencyMs));
  const maxRetry = Math.max(retryRateThreshold * 1.5, ...data.map((d) => d.retryRate));
  const barW = data.length ? Math.max(2, width / data.length - 2) : 2;

  const volumeBreach = stats.latestDrop > volumeDropThreshold;
  const retryBreach = stats.retry > retryRateThreshold;

  return (
    <section
      className="ops-health-widget"
      aria-label="Ops health: 30-day volume, p95 latency and retry rate"
      style={{ width }}
    >
      <header className="ops-health-widget__header">
        <h3>Throughput &amp; Reliability — 30d</h3>
        <span className="ops-health-widget__knowledge" title="Net new knowledge entries in the last 30 days">
          Knowledge growth: <strong>+{stats.knowledgeGrowth}</strong>
          {stats.knowledgeTotal != null && <em> (total {stats.knowledgeTotal})</em