```tsx
import React, { useMemo } from "react";

/**
 * Learning Curve — dashboard widget.
 *
 * Renders three time series over the trailing 30 days:
 *   1. Retrieval-hit rate  — fraction of tasks whose kb search returned a
 *      hit scoring above HIT_THRESHOLD.
 *   2. Median tokens/task  — split into two cohorts: tasks that retrieved a
 *      playbook vs. novel tasks that retrieved nothing.
 *   3. Cumulative playbook count.
 *
 * Plus a delta row (week-over-week change per series) and a red flag when the
 * hit rate stays below HIT_FLAG_PCT for HIT_FLAG_DAYS consecutive days.
 */

export const WINDOW_DAYS = 30;
export const HIT_THRESHOLD = 0.62; // kb search score considered a "hit"
export const HIT_FLAG_PCT = 25; // red-flag threshold, percent
export const HIT_FLAG_DAYS = 3; // consecutive days below threshold
export const NOVEL_TASK_SCORE = 0; // retrieval score for a novel task

export interface DailyLearningPoint {
  /** ISO date, YYYY-MM-DD */
  date: string;
  tasks: number;
  hits: number;
  /** median tokens per task among tasks that retrieved a playbook */
  medianTokensRetrieved: number | null;
  /** median tokens per task among novel tasks (no playbook retrieved) */
  medianTokensNovel: number | null;
  /** cumulative playbooks in the store as of end of day */
  cumulativePlaybooks: number;
}

export interface LearningCurveWidgetProps {
  /** Oldest-first, exactly WINDOW_DAYS entries. */
  data: DailyLearningPoint[];
  onDayClick?: (date: string) => void;
}

const pct = (n: number) => `${n.toFixed(1)}%`;
const signed = (n: number, unit: string, digits = 1) =>
  `${n > 0 ? "+" : n < 0 ? "" : ""}${n.toFixed(digits)}${unit}`;

function hitRate(d: DailyLearningPoint): number {
  return d.tasks === 0 ? 0 : (d.hits / d.tasks) * 100;
}

/** Consecutive-day run of hit rate below HIT_FLAG_PCT, ending at the last day. */
function trailingLowRun(data: DailyLearningPoint[]): number {
  let run = 0;
  for (let i = data.length - 1; i >= 0; i--) {
    if (hitRate(data[i]) < HIT_FLAG_PCT) run++;
    else break;
  }
  return run;
}

/** Mean of the trailing 7 days, used for the week-over-week delta. */
function trailingMean(values: number[], from: number, to: number): number {
  const slice = values.slice(from, to).filter((v) => v !== null && !Number.isNaN(v));
  if (slice.length === 0) return 0;
  return slice.reduce((a, b) => a + b, 0) / slice.length;
}

const deltaColor = (n: number, goodWhenUp: boolean) =>
  n === 0 ? "text-gray-400" : (n > 0) === goodWhenUp ? "text-emerald-600" : "text-rose-600";

export const LearningCurveWidget: React.FC<LearningCurveWidgetProps> = ({ data, onDayClick }) => {
  const view = useMemo(() => data.slice(-WINDOW_DAYS), [data]);

  const hitRates = view.map(hitRate);
  const retrieved = view.map((d) => d.medianTokensRetrieved ?? NaN);
  const novel = view.map((d) => d.medianTokensNovel ?? NaN);
  const playbooks = view.map((d) => d.cumulativePlaybooks);

  const last = view[view.length - 1];
  const prevWeek = view[view.length - 8];

  const dHit = trailingMean(hitRates, view.length - 7, view.length) -
    trailingMean(hitRates, view.length - 14, view.length - 7);
  const dRetrieved =
    trailingMean(retrieved, view.length - 7, view.length) -
    trailingMean(retrieved, view.length - 14, view.length - 7);
  const dNovel =
    trailingMean(novel, view.length - 7, view.length) -
    trailingMean(novel, view.length - 14, view.length - 7);
  const dPlaybooks = last.cumulativePlaybooks - prevWeek.cumulativePlaybooks;

  const lowRun = trailingLowRun(view);
  const flagged = lowRun >= HIT_FLAG_DAYS;

  const maxPlaybooks = Math.max(...playbooks, 1);

  return (
    <section
      className="rounded-lg border border-gray-200 bg-white p-4 shadow-sm"
      aria-label="Learning Curve"
    >
      <header className="mb-3 flex items-baseline justify-between">
        <div>
          <h2 className="text-sm font-semibold text-gray-900">Learning Curve</h2>
          <p className="text-xs text-gray-500">
            Trailing {WINDOW_DAYS} days · hit threshold {HIT_THRESHOLD}
          </p>
        </div>
        {flagged && (
          <span
            role="alert"
            className="rounded bg-rose-50 px-2 py-1 text-xs font-semibold text-rose-700 ring-1 ring-rose-200"
          >
            Hit rate below {HIT_FLAG_PCT}% for {lowRun} consecutive days
          </span>
        )}
      </header>

      {/* Series 1 — retrieval-hit rate */}
      <div className="mb-4">
        <div className="flex items-baseline justify-between text-xs">
          <span className="font-medium text-gray-700">Retrieval-hit rate</span>
          <span className={flagged ? "text-rose-600" : "text-gray-500"}>
            {pct(hitRates[hitRates.length - 1])}
          </span>
        </div>
        <div className="mt-1 flex h-12 items-end gap-px">
          {hitRates.map((r, i) => (
            <button
              key={view[i].date}
              type="button"
              title={`${view[i].date}: ${pct(r)} (${view[i].hits}/${view[i].tasks} tasks)`}
              onClick={() => onDayClick?.(view[i].date)}
              className={`flex-1 rounded-t ${
                r < HIT_FLAG_PCT ? "bg-rose-400" : "bg-indigo-400"
              }`}
              style={{ height: `${Math.max(2, r)}%` }}
            />
          ))}
        </div>
      </div>

      {/* Series 2 — median tokens per task, cohort split */}
      <div className="mb-4">
        <div className="flex items-baseline justify-between text-xs">
          <span className="font-medium text-gray-700">Median tokens / task</span>
          <span className="text-gray-500">
            retrieved {last.medianTokensRetrieved ?? "—"} · novel {last.medianTokensNovel ?? "—"}
          </span>
        </div>
        <div className="mt-1 flex h-12 items-end gap-px">
          {view.map((d, i) => {
            const r = retrieved[i];
            const n = novel[i];
            const max = Math.max(r || 0, n || 0, 1);
            return (
              <div key={d.date} className="flex flex-1 flex-col justify-end gap-px">
                <div
                  className="w-full bg-emerald-400"
                  title={`${d.date} retrieved: ${Number.isNaN(r) ? "n/a" : r}`}
                  style={{ height: `${Number.isNaN(r) ? 0 : (r / max) * 100}%` }}
                />
                <div
                  className="w-full bg-amber-400"
                  title={`${d.date} novel: ${Number.isNaN(n) ? "n/a" : n}`}
                  style={{ height: `${Number.isNaN(n) ? 0 : (n / max) * 100