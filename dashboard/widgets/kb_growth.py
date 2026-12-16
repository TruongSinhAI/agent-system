import React, { useMemo } from "react";

/**
 * Dashboard widgets.
 *
 * Cards rendered side by side in the dashboard grid:
 *   1. Task Volume      (existing)
 *   2. Success Rate     (existing)
 *   3. KB Growth        (new)
 *   4. Learning         (new — dual-series 30-day chart)
 *   5. Knowledge Flywheel (new — four-panel flywheel + weekly digest job)
 *   6. Knowledge & Reliability (new — KB sparkline + task mix + p95 trend)
 */

export type DailyCount = { date: string; count: number };

export type TagCount = { tag: string; count: number };

export type KbGrowthData = {
  /** New knowledge entries per day, oldest -> newest, length 30. */
  sparkline: DailyCount[];
  /** Tags ranked by entry count, already truncated to 10. */
  topTags: TagCount[];
  /** Task types seen today. */
  todayTaskTypes: string[];
  /** Task types with >= 1 matching KB entry. */
  coveredTaskTypes: string[];
};

export type LearningPoint = {
  date: string;
  /** Entries added that day (the cumulative series is derived from these). */
  entries: number;
  /** Retrievals actually used / total retrievals, 0-100. */
  hitRate: number;
};

export type LearningData = {
  /** Per-day entries + hit rate, oldest -> newest, length 30. */
  series: LearningPoint[];
  /** Total KB entries over the window. */
  totalEntries: number;
  /** Share of retrievals whose result was actually reused, 0-100. */
  reuseRate: number;
  /** Most frequent retrieval signature in the window. */
  topPattern: string;
};

/* ------------------------------------------------------------------ */
/* Knowledge Flywheel types                                             */
/* ------------------------------------------------------------------ */

export type IntentStat = {
  intent: string;
  /** Requests routed to this intent in the window. */
  volume: number;
  /** Median end-to-end latency, milliseconds. */
  medianLatencyMs: number;
  /** Mean quality score, 0-1. */
  qualityScore: number;
};

export type NearMiss = {
  id: string;
  /** Query that failed to clear the promotion threshold. */
  query: string;
  /** Best retrieval score observed, 0-1. */
  score: number;
  /** How many times this near-miss has recurred. */
  recurrences: number;
  /** Suggested rule body, pre-filled for the promote action. */
  proposedRule: string;
};

export type FlywheelData = {
  /** Total KB entries. */
  entryCount: number;
  /** Growth over the last 7 days. */
  growth7d: number;
  /** Growth over the last 30 days. */
  growth30d: number;
  /** Daily entry counts for the sparkline, oldest -> newest, length 30. */
  sparkline: DailyCount[];
  /** Per-intent routing / latency / quality rollup. */
  intents: IntentStat[];
  /** Queries that nearly cleared the promotion threshold. */
  nearMisses: NearMiss[];
  /** ISO date of the next scheduled weekly digest job. */
  nextDigestAt: string;
};

/* ------------------------------------------------------------------ */
/* Knowledge & Reliability types                                        */
/* ------------------------------------------------------------------ */

/**
 * Payload for `GET /api/dashboard/summary`.
 *
 * The endpoint returns a flat object:
 *   { kb_entries, kb_delta_7d, task_mix, p50_ms, p95_ms, retry_rate, quality_p10 }
 *
 * `task_mix` is a map of task type -> request count, straight from the
 * collector stream. `p95_trend` and `kb_sparkline` are derived server-side
 * from the same 30-day window so the widget can render both charts without a
 * second round trip.
 */
export type TaskMixEntry = { taskType: string; count: number };

export type KbReliabilityData = {
  /** Total knowledge-base entries right now. */
  kbEntries: number;
  /** Day-over-day / 7-day delta in entries; negative when the KB shrank. */
  kbDelta7d: number;
  /** New entries per day, oldest -> newest, length 30. */
  kbSparkline: DailyCount[];
  /** Task-type mix from the collector stream, descending by count. */
  taskMix: TaskMixEntry[];
  /** Median end-to-end latency, milliseconds. */
  p50Ms: number;
  /** 95th-percentile end-to-end latency, milliseconds. */
  p95Ms: number;
  /** Per-day p95 latency, oldest -> newest, length 30. */
  p95Trend: DailyCount[];
  /** Retries / total requests, 0-1. */
  retryRate: number;
  /** 10th-percentile quality score, 0-1. */
  qualityP10: number;
};

const WIDGET_DAYS = 30;

/** Largest task-mix count, used to normalise the horizontal bars. */
function maxTaskMixCount(mix: TaskMixEntry[]): number {
  return mix.reduce((max, entry) => (entry.count > max ? entry.count : max), 0);
}

/** Largest value in a daily series, used to normalise sparkline heights. */
function maxSeriesValue(series: DailyCount[]): number {
  return series.reduce((max, point) => (point.count > max ? point.count : max), 0);
}

/**
 * Panel 1 — knowledge-base entry count as a 30-day sparkline with the
 * day-over-day delta called out in the header.
 */
function KbSparklinePanel({ data }: { data: KbReliabilityData }) {
  const peak = maxSeriesValue(data.kbSparkline);
  const delta = data.kbDelta7d;
  const deltaLabel = `${delta >= 0 ? "+" : ""}${delta}`;

  return (
    <section className="panel panel--kb-sparkline">
      <header className="panel__header">
        <h3>Knowledge base</h3>
        <span className="panel__delta" data-tone={delta >= 0 ? "up" : "down"}>
          {deltaLabel} / 7d
        </span>
      </header>
      <p className="panel__value">{data.kbEntries.toLocaleString()} entries</p>
      <svg
        className="sparkline"
        viewBox={`0 0 ${WIDGET_DAYS * 4} 24`}
        preserveAspectRatio="none"
        role="img"
        aria-label="Knowledge base entries over the last 30 days"
      >
        {data.kbSparkline.map((point, index) => {
          const height = peak === 0 ? 0 : (point.count / peak) * 24;
          return (
            <rect
              key={point.date}
              x={index * 4}
              y={24 - height}
              width={3}
              height={height}
            />
          );
        })}
      </svg>
    </section>
  );
}

/**
 * Panel 2 — task-type mix as a horizontal bar chart, sourced from the
 * collector stream and normalised against the busiest task type.
 */
function TaskMixPanel({ data }: { data: KbReliabilityData }) {
  const max = maxTaskMixCount(data.taskMix);

  return (
    <section className="panel panel--