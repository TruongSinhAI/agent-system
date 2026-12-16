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
 * 10. Knowledge Compounding (health): four panels — (a) KB size with its
 *     weekly delta, (b) top 10 entries by hit_count alongside the bottom 10
 *     stale candidates, (c) retrieval coverage as the percentage of tasks
 *     where a knowledge entry was injected, trended daily, and (d) a
 *     contradiction log of entries whose guidance was overridden by a later
 *     successful trace. Rendered into the daily summary email via
 *     buildKbCompoundingDigestSection(), and mirrored by the `kb health`
 *     CLI which emits the same four numbers as JSON (see KB_HEALTH_CLI).
 * 11. KB Growth (trace clusters): three panels — (a) KB entry count over the
 *     last 30 days as a sparkline, (b) top 5 trace clusters by volume with
 *     their current KB coverage status (covered/uncovered), and (c) a
 *     'coverage gap' list of clusters with >=5 occurrences and no KB entry.
 *     Also available from the CLI as `kb-growth --gaps`, which prints the
 *     same gap list as plain text for scripted use (see KB_GROWTH_CLI_ALIAS).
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

/* ------------------------------------------------------------------ */
/* KB Growth (trace clusters)                                          */
/* ------------------------------------------------------------------ */

/** Trace-cluster panel is capped to this many rows. */
export const KB_GROWTH_TRACE_LIMIT = 5;

/** Clusters below this occurrence count are not listed as coverage gaps. */
export const KB_GROWTH_GAP_MIN_OCCURRENCES = 5;

/** CLI alias printing the coverage-gap list as plain text. */
export const KB_GROWTH_CLI_ALIAS = "kb-growth --gaps";

/** A cluster of near-identical traces, with its KB coverage status. */
export interface TraceCluster {
  /** Stable cluster id */
  id: string;
  /** Human-readable cluster label (e.g. tool-chain signature) */
  label: string;
  /** Number of traces grouped into this cluster in the window */
  occurrences: number;
  /** True when at least one KB entry matches this cluster */
  covered: boolean;
  /** KB entry id backing `covered`, when present */
  kbEntryId?: string;
}

export interface KbGrowthWidgetProps {
  /** 30-day KB entry-count series feeding the sparkline panel */
