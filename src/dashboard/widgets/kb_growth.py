```tsx
import React, { useEffect, useMemo, useState } from "react";

/**
 * KB Growth & Reuse dashboard widget.
 *
 * Panels:
 *  1. 30-day sparkline of knowledge entries per day (total + daily new).
 *  2. Top 10 knowledge entries by reuse count, each with a last-used timestamp.
 *  3. Coverage gaps: task_types with high volume and zero matching knowledge
 *     entries, each with a one-click "promote to playbook" action.
 *  4. Knowledge Compounding: paired 30-day sparklines for KB entry count
 *     (with day-over-day delta) and reuse rate (with a 60% target line).
 *  5. KB Growth: entry-count sparkline for knowledge/base.jsonl with a
 *     day-over-day delta, a top-10 task-type volume bar chart with an
 *     overlaid "KB coverage %" marker, and a coverage-gap list of
 *     zero-retrieval task types whose rows open `kb ingest` pre-filled.
 *  6. Knowledge Compounding (two-series): cumulative knowledge entries and
 *     retrieval-hit rate (retrievals that changed a task's output divided by
 *     total retrievals) over a 30-day window, with the top 5 entries by
 *     retrieval-hit rate and the 5 oldest entries never retrieved listed
 *     beneath the chart.
 *
 * Routing: mounted at /dashboard#kb (see DASHBOARD_KB_ANCHOR).
 * Digest:  rendered into the daily digest email via buildKbDigestSection(),
 *          which now also appends buildKbCompoundingDigestSection().
 */

export interface KnowledgeSeriesPoint {
  /** ISO date (YYYY-MM-DD) */
  date: string;
  /** Total KB entries existing at end of this day */
  entryCount: number;
  /** Entries created on this day */
  newEntries: number;
}

export interface KnowledgeEntryReuse {
  /** Stable knowledge entry id */
  id: string;
  /** Entry title */
  title: string;
  /** Number of times the entry was applied to a task */
  reuseCount: number;
  /** ISO timestamp of the most recent reuse */
  lastUsedAt: string;
}

export interface CoverageGap {
  /** Task type with no matching knowledge entries */
  taskType: string;
  /** Volume of tasks of this type in the window */
  volume: number;
  /** Optional sample task ids backing the gap, for the promote payload */
  sampleTaskIds?: string[];
  /** Suggested playbook title; falls back to the task type string */
  suggestedTitle?: string;
}

export interface KnowledgeCoverage {
  /** Tasks executed today */
  tasksToday: number;
  /** Tasks today that matched an existing knowledge entry */
  matchedToday: number;
}

export interface KnowledgeCoverageWidgetProps {
  series: KnowledgeSeriesPoint[];
  coverage: KnowledgeCoverage;
  /** Top knowledge entries by reuse; sliced to REUSE_LIMIT internally */
  reuse: KnowledgeEntryReuse[];
  /** Task types with high volume and zero matching knowledge entries */
  gaps: CoverageGap[];
  /** Invoked by the "promote to playbook" action on a coverage gap */
  onPromote?: (gap: CoverageGap) => void;
}

/** Anchor used by the dashboard router to deep-link this widget. */
export const DASHBOARD_KB_ANCHOR = "kb";

/** Number of days rendered by every sparkline in this widget. */
export const KB_WINDOW_DAYS = 30;

/** Reuse leaderboard is capped to this many rows. */
export const REUSE_LIMIT = 10;

/** Target line drawn under the reuse-rate series. */
export const REUSE_TARGET_RATE = 0.6;

/* ------------------------------------------------------------------ */
/* KB Growth                                                           */
/* ------------------------------------------------------------------ */

/** Anchor used by the dashboard router to deep-link the KB Growth panel. */
export const KB_GROWTH_ANCHOR = "kb-growth";

/** Path of the JSONL corpus whose entry count is sparklined. */
export const KB_BASE_PATH = "knowledge/base.jsonl";

/** Path of the index the KB Growth widget polls for fresh counts. */
export const KB_INDEX_PATH = "knowledge/index.json";

/** Poll interval for the KB Growth widget: every 5 minutes. */
export const KB_GROWTH_REFRESH_MS = 5 * 60 * 1000;

/** Task-type bar chart is capped to this many rows. */
export const TASK_TYPE_LIMIT = 10;

/** Task types below this volume are not considered for the gap list. */
export const GAP_MIN_VOLUME = 5;

/** One day of the KB Growth panel. */
export interface KbGrowthPoint {
  /** ISO date (YYYY-MM-DD) */
  date: string;
  /** Lines in knowledge/base.jsonl at end of this day */
  entryCount: number;
}

/** One task type in the volume bar chart. */
export interface TaskTypeVolume {
  /** Task type slug, e.g. "refund_triage" */
  taskType: string;
  /** Number of tasks of this type in the window */
  volume: number;
  /** Share of those tasks that retrieved >=1 KB entry, in [0, 1] */
  coverageRate: number;
}

export interface KbGrowthWidgetProps {
  /** 30 daily entry counts for knowledge/base.jsonl, oldest first */
  series: KbGrowthPoint[];
  /** Top task types by volume, with per-type retrieval coverage */
  taskTypes: TaskTypeVolume[];
  /** Optional override of the rendered window (defaults to KB_WINDOW_DAYS) */
  windowDays?: number;
  /** Optional override of the poll interval (defaults to KB_GROWTH_REFRESH_MS) */
  refreshMs?: number;
  /** Optional override of the index that is polled (defaults to KB_INDEX_PATH) */
  indexPath?: string;
  /** Invoked when a zero-coverage row is clicked to open `kb ingest` */
  onIngest?: (taskType: string) => void;
}

/** Builds the `kb ingest` invocation pre-filled for a task type. */
export function buildKbIngestCommand(taskType: string): string {
  return `kb ingest --task-type ${taskType} --source ${KB_INDEX_PATH}`;
}

/** Day-over-day delta of the trailing entry count; null when undefined. */
function kbGrowthDelta(points: KbGrowthPoint[]): number | null {
  if (points.length < 2) return null;
  return points[points.length - 1].entryCount - points[points.length - 2].entryCount;
}

/* ------------------------------------------------------------------ */
/* Knowledge Compounding                                              */
/* ------------------------------------------------------------------ */

/**
 * One day of the four Knowledge Compounding series.
 *
 * All rates are fractions in [0, 1]; all medians are per-task.
 */
export interface KnowledgeCompoundingPoint {
  /** ISO date (YYYY-MM-DD) */
  date: string;
  /** Series 1a — KB entries existing at end of day */
  entryCount: number;
  /** Series 1b — day-over-day change in entryCount */
  entryDelta: number;
  /** Series 2 — share of tasks that hit >=1 KB entry at prompt assembly */
  hitRate: number;
  /** Series 3a — median