```tsx
// QualityTrendWidget.tsx
//
// Replaces the previous single-metric "success rate" headline (pinned at 100.0%,
// zero information) with a four-panel quality trend view.
//
// Headline metric: first-attempt success rate.
//   A task counts as NON-first-attempt if it needed a retry or took a fallback
//   path (fallback tool, fallback prompt, fallback model, manual escalation).
// Raw success rate is retained as a small secondary figure only.

import React, { useMemo } from "react";

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

export interface TaskTypeLatencyDay {
  /** ISO date (YYYY-MM-DD) */
  date: string;
  p50_ms: number;
  p95_ms: number;
}

export interface TaskTypeLatencySeries {
  task_type: string;
  days: TaskTypeLatencyDay[]; // last 7 days, oldest first
}

export interface TaskTypeVolumeDay {
  date: string;
  tasks: number;
  tool_calls: number;
  tokens: number;
}

export interface TaskTypeVolumeSeries {
  task_type: string;
  days: TaskTypeVolumeDay[];
}

export interface QualityTrendData {
  /** window = last 7 days */
  latency_by_task_type: TaskTypeLatencySeries[];
  volume_by_task_type: TaskTypeVolumeSeries[];

  /** first-attempt accounting, per task_type, over the same window */
  first_attempt: {
    task_type: string;
    tasks: number;
    first_attempt_tasks: number;
    retry_tasks: number;
    fallback_tasks: number;
  }[];

  /** raw success rate, kept only as a secondary figure */
  raw_success_rate_pct: number;

  /** knowledge-base entries with no usage in the trailing 14 days */
  stale_kb_entries: {
    entry_id: string;
    title: string;
    last_used_at: string | null; // null => never used
    days_since_last_use: number | null;
    collection: string;
  }[];

  stale_kb_threshold_days: number;
}

export interface QualityTrendWidgetProps {
  data: QualityTrendData;
  /** days of inactivity before a KB entry is considered stale (default 14) */
  staleThresholdDays?: number;
  onKbEntryClick?: (entryId: string) => void;
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

const SPARK_W = 120;
const SPARK_H = 24;

function sparkPath(values: number[], w = SPARK_W, h = SPARK_H): string {
  if (values.length === 0) return "";
  if (values.length === 1) return `M0,${h / 2} L${w},${h / 2}`;
  const max = Math.max(...values);
  const min = Math.min(...values);
  const span = max - min || 1;
  const step = w / (values.length - 1);
  return values
    .map((v, i) => {
      const x = i * step;
      const y = h - ((v - min) / span) * (h - 2) - 1;
      return `${i === 0 ? "M" : "L"}${x.toFixed(1)},${y.toFixed(1)}`;
    })
    .join(" ");
}

function Sparkline({
  values,
  color,
  label,
}: {
  values: number[];
  color: string;
  label: string;
}) {
  if (values.length === 0) {
    return <span className="qt-spark qt-spark--empty">{label}: no data</span>;
  }
  const last = values[values.length - 1];
  return (
    <span className="qt-spark" title={`${label} (last 7d)`}>
      <svg width={SPARK_W} height={SPARK_H} role="img" aria-label={label}>
        <path d={sparkPath(values)} fill="none" stroke={color} strokeWidth={1.5} />
      </svg>
      <span className="qt-spark__last">{formatMs(last)}</span>
    </span>
  );
}

function formatMs(ms: number): string {
  if (ms >= 1000) return `${(ms / 1000).toFixed(2)}s`;
  return `${Math.round(ms)}ms`;
}

function formatCount(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}k`;
  return String(Math.round(n));
}

function pct(numerator: number, denominator: number): number {
  if (denominator <= 0) return 0;
  return (numerator / denominator) * 100;
}

function mean(values: number[]): number {
  if (values.length === 0) return 0;
  return values.reduce((a, b) => a + b, 0) / values.length;
}

// ---------------------------------------------------------------------------
// Widget
// ---------------------------------------------------------------------------

export const QualityTrendWidget: React.FC<QualityTrendWidgetProps> = ({
  data,
  staleThresholdDays = data.stale_kb_threshold_days ?? 14,
  onKbEntryClick,
}) => {
  // --- Headline: first-attempt success rate -------------------------------
  const firstAttempt = useMemo(() => {
    const totals = data.first_attempt.reduce(
      (acc, row) => {
        acc.tasks += row.tasks;
        acc.first += row.first_attempt_tasks;
        acc.retries += row.retry_tasks;
        acc.fallbacks += row.fallback_tasks;
        return acc;
      },
      { tasks: 0, first: 0, retries: 0, fallbacks: 0 }
    );
    return {
      ...totals,
      rate: pct(totals.first, totals.tasks),
    };
  }, [data.first_attempt]);

  // --- Panel 2: mean tool-calls-per-task / mean tokens-per-task -----------
  const perTaskMeans = useMemo(() => {
    const rows = data.volume_by_task_type.map((s) => {
      const tasks = s.days.reduce((a, d) => a + d.tasks, 0);
      const toolCalls = s.days.reduce((a, d) => a + d.tool_calls, 0);
      const tokens = s.days.reduce((a, d) => a + d.tokens, 0);
      return {
        task_type: s.task_type,
        tasks,
        tool_calls_per_task: tasks > 0 ? toolCalls / tasks : 0,
        tokens_per_task: tasks > 0 ? tokens / tasks : 0,
      };
    });
    const allTasks = rows.reduce((a, r) => a + r.tasks, 0);
    const allToolCalls = rows.reduce(
      (a, r) => a + r.tool_calls_per_task * r.tasks,
      0
    );
    const allTokens = rows.reduce((a, r) => a + r.tokens_per_task * r.tasks, 0);
    return {
      rows,
      overall_tool_calls_per_task: allTasks > 0 ? allToolCalls / allTasks : 0,
      overall_tokens_per_task: allTasks > 0 ? allTokens /