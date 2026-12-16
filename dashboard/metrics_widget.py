```tsx
/**
 * Knowledge Velocity — dashboard widget
 *
 * Renders four series:
 *   1. kbEntriesAddedPerDay      — KB entries added per day
 *   2. retrievalHitRate          — tasks where a KB entry was injected / all tasks
 *   3. retrievalAdoptionRate     — injected entries actually followed / injected
 *   4. medianTaskDuration        — split by reused vs. cold-start
 *
 * Plus: a 7-day sparkline and an alert when hit rate < 20% for 3 consecutive days.
 */

import React, { useMemo } from "react";

// ---------------------------------------------------------------- types

export type DayBucket = {
  date: string; // ISO yyyy-mm-dd
  kbEntriesAdded: number;
  tasks: number;
  tasksWithInjection: number;
  injectionsFollowed: number;
  durationsReusedMs: number[];
  durationsColdStartMs: number[];
};

export type KnowledgeVelocityProps = {
  days: DayBucket[]; // ascending by date, last element = today
  sparklineWindow?: number; // default 7
  alertThreshold?: number; // default 0.20
  alertConsecutiveDays?: number; // default 3
  onAlertDismiss?: () => void;
};

// ---------------------------------------------------------------- helpers

const median = (xs: number[]): number => {
  if (xs.length === 0) return NaN;
  const s = [...xs].sort((a, b) => a - b);
  const mid = s.length >> 1;
  return s.length % 2 ? s[mid] : (s[mid - 1] + s[mid]) / 2;
};

const ratio = (num: number, den: number): number => (den === 0 ? NaN : num / den);

const pct = (v: number): string => (Number.isNaN(v) ? "—" : `${(v * 100).toFixed(1)}%`);

const mins = (ms: number): string =>
  Number.isNaN(ms) ? "—" : `${(ms / 60000).toFixed(1)}m`;

// ---------------------------------------------------------------- derived series

type Series = {
  date: string;
  kbEntriesAdded: number;
  hitRate: number;
  adoptionRate: number;
  medianReusedMs: number;
  medianColdStartMs: number;
};

const buildSeries = (days: DayBucket[]): Series[] =>
  days.map((d) => ({
    date: d.date,
    kbEntriesAdded: d.kbEntriesAdded,
    hitRate: ratio(d.tasksWithInjection, d.tasks),
    adoptionRate: ratio(d.injectionsFollowed, d.tasksWithInjection),
    medianReusedMs: median(d.durationsReusedMs),
    medianColdStartMs: median(d.durationsColdStartMs),
  }));

// ---------------------------------------------------------------- alert rule

/**
 * Alert fires when hit rate is below `threshold` for `consecutiveDays`
 * consecutive trailing days. NaN days (no tasks) do not break the streak
 * but also do not extend it.
 */
const evaluateAlert = (
  series: Series[],
  threshold: number,
  consecutiveDays: number
): { active: boolean; streak: number; since?: string } => {
  let streak = 0;
  let since: string | undefined;

  for (let i = series.length - 1; i >= 0; i--) {
    const hr = series[i].hitRate;
    const below = !Number.isNaN(hr) && hr < threshold;
    if (below) {
      if (streak === 0) since = series[i].date;
      streak += 1;
    } else if (!Number.isNaN(hr)) {
      break;
    }
  }

  return { active: streak >= consecutiveDays, streak, since };
};

// ---------------------------------------------------------------- sparkline

const Sparkline: React.FC<{
  values: number[];
  width?: number;
  height?: number;
  threshold?: number;
}> = ({ values, width = 140, height = 28, threshold }) => {
  const pts = useMemo(() => {
    const clean = values.filter((v) => !Number.isNaN(v));
    if (clean.length < 2) return "";
    const max = Math.max(...clean, threshold ?? -Infinity);
    const min = Math.min(...clean, threshold ?? Infinity);
    const span = max - min || 1;
    return clean
      .map((v, i) => {
        const x = (i / (clean.length - 1)) * width;
        const y = height - ((v - min) / span) * height;
        return `${x.toFixed(1)},${y.toFixed(1)}`;
      })
      .join(" ");
  }, [values, width, height, threshold]);

  if (!pts) return <span className="kv-sparkline kv-sparkline--empty">no data</span>;

  return (
    <svg
      className="kv-sparkline"
      width={width}
      height={height}
      viewBox={`0 0 ${width} ${height}`}
      role="img"
      aria-label="7-day trend"
    >
      <polyline points={pts} fill="none" stroke="currentColor" strokeWidth="1.5" />
    </svg>
  );
};

// ---------------------------------------------------------------- widget

const KnowledgeVelocity: React.FC<KnowledgeVelocityProps> = ({
  days,
  sparklineWindow = 7,
  alertThreshold = 0.2,
  alertConsecutiveDays = 3,
  onAlertDismiss,
}) => {
  const series = useMemo(() => buildSeries(days), [days]);
  const last = series[series.length - 1];
  const spark = series.slice(-sparklineWindow);
  const alert = useMemo(
    () => evaluateAlert(series, alertThreshold, alertConsecutiveDays),
    [series, alertThreshold, alertConsecutiveDays]
  );

  if (!last) {
    return <div className="kv-widget kv-widget--empty">No knowledge activity yet.</div>;
  }

  return (
    <section className="kv-widget" aria-label="Knowledge Velocity">
      <header className="kv-widget__header">
        <h3>Knowledge Velocity</h3>
        {alert.active && (
          <div className="kv-alert kv-alert--critical" role="alert">
            KB hit rate below {pct(alertThreshold)} for {alert.streak} consecutive days
            {alert.since ? ` (since ${alert.since})` : ""}.
            {onAlertDismiss && (
              <button type="button" onClick={onAlertDismiss}>
                Dismiss
              </button>
            )}
          </div>
        )}
      </header>

      <div className="kv-widget__grid">
        <div className="kv-metric">
          <span className="kv-metric__label">KB entries added / day</span>
          <span className="kv-metric__value">{last.kbEntriesAdded}</span>
          <Sparkline values={spark.map((s) => s.kbEntriesAdded)} />
        </div>

        <div className="kv-metric">
          <span className="kv-metric__label">Retrieval hit rate</span>
          <span
            className={`kv-metric__value${
              !Number.isNaN(last.hitRate) && last.hitRate < alertThreshold
                ? " kv-metric__value--warn"
                : ""
            }`}
          >
            {pct(last.hitRate)}
          </span>
          <Sparkline
            values={spark.map((s) => s.hitRate)}
            threshold={alertThreshold}
          />
        </div>

        <div className="kv-metric">
          <span className="kv-metric__label">Retrieval adoption rate</span>
          <span className="kv-metric__value">{pct(last.adoptionRate)}</span>
          <Sparkline values={spark.map((s) => s.adoptionRate)} />
        </div>

        <div className="kv-metric">
          <span className="kv-metric__label">Median task duration</span>
          <span className="kv-metric__value">
            reused {mins(last.medianReusedMs)} · cold {mins(last.medianColdStart