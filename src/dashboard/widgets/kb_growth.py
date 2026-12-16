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
 *  7. Knowledge Coverage: KB entry count with its 7-day delta, the top 5
 *     tool_chains by seen_count, a coverage bar for the share of today's 96
 *     tasks whose tool_chain matched an existing KB entry, and the count of
 *     promoted playbooks. Refreshes on every task completion.
 *  8. Knowledge Compounding (four-panel): (a) KB entry count as a 30-day
 *     sparkline, (b) top 5 task signatures by hit count, (c) a compounding
 *     score = (tasks executed with KB context) / (total tasks), and
 *     (d) mean duration_ms for KB-assisted vs. cold-start tasks rendered as
 *     a paired bar chart. Registered in `src/dashboard/registry.py` under the
 *     'Learning' section (see KB_COMPOUNDING_REGISTRY_ENTRY).
 *  9. Knowledge Velocity: 30-day sparkline of KB entries added / merged /
 *     archived per day, top 5 strategies by times_used, a coverage bar for
 *     the share of today's 141 tasks that matched an existing KB entry vs.
 *     ran cold, and the median duration_ms for KB-matched vs. cold tasks.
 *     The same payload is exposed at `GET /api/kb/stats` for external
 *     monitoring (see KB_STATS_ENDPOINT).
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
}

/* ------------------------------------------------------------------ */
/* Knowledge Velocity                                                  */
/* ------------------------------------------------------------------ */

/** Anchor used by the dashboard router to deep-link the Knowledge Velocity panel. */
export const KB_VELOCITY_ANCHOR = "kb-velocity";

/** Window rendered by the Knowledge Velocity sparkline. */
export const KB_VELOCITY_WINDOW_DAYS = 30;

/** Strategy leaderboard is capped to this many rows. */
export const KB_VELOCITY_STRATEGY_LIMIT = 5;

/** Tasks executed today, used as the denominator of the coverage bar. */
export const KB_VELOCITY_TASKS_TODAY = 141;

/** Endpoint exposing the identical Knowledge Velocity payload. */
export const KB_STATS_ENDPOINT = "/api/kb/stats";

/** One day of the Knowledge Velocity sparkline. */
export interface KbVelocityPoint {
  /** ISO date (YYYY-MM-DD) */
  date: string;
  /** Entries added on this day */
  added: number;
  /** Entries merged into an existing entry on this day */
  merged: number;
  /** Entries archived on this day */
