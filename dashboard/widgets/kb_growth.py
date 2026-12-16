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
 *   7. Knowledge Compounding (new — cumulative KB vs. tasks, top reused
 *      entries, low-ratio alert; first widget in `dashboard/layout.yaml`)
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
 *