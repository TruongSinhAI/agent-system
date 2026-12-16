/**
 * Learning & Coverage — dashboard widget.
 *
 * Renders three panels:
 *   1. Weekly task volume line chart, split by outcome class
 *      (verified_success / success_unverified / failed).
 *   2. Task-type histogram: retrieved KB entries > 0 vs. == 0.
 *   3. "Knowledge gaps": top 10 task clusters by repetition with zero KB
 *      coverage, each exposed as a one-click `kb distill --cluster <id>` action.
 *
 * Plus two learning surfaces:
 *   4. Learning Curve — 30-day plot of KB entry count, KB retrieval hit-rate
 *      and average tokens-per-task, with a red band over flat entry-count runs.
 *   5. Weekly Digest — a generated markdown report delivered weekly: total
 *      tasks, quality_rate, p95 latency, total cost, new KB entries, top-3
 *      most-retrieved playbooks, and a repeat-task savings estimate.
 *
 * Data is loaded from the metrics store on page load and served from a
 * 24h cache (localStorage + in-memory mirror) when the entry is still fresh.
 */

import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type CSSProperties,
} from "react";

/* ------------------------------------------------------------------ */
/* Types                                                               */
/* ------------------------------------------------------------------ */

export type OutcomeClass =
  | "verified_success"
  | "success_unverified"
  | "failed";

export interface WeeklyTaskBucket {
  /** ISO week start, YYYY-MM-DD. */
  weekStart: string;
  counts: Record<OutcomeClass, number>;
}

export interface TaskTypeCoverage {
  taskType: string;
  /** Tasks whose retrieval returned > 0 KB entries. */
  withKb: number;
  /** Tasks whose retrieval returned 0 KB entries. */
  withoutKb: number;
}

export interface KnowledgeGapCluster {
  clusterId: string;
  label: string;
  taskType: string;
  /** How often this cluster has repeated. */
  repetitions: number;
  lastSeen: string;
  sampleQueries: string[];
  /** Always 0 for gap clusters; kept for defensive filtering. */
  kbEntries: number;
}

export interface LearningCoverageSnapshot {
  generatedAt: string;
  weeks: WeeklyTaskBucket[];
  taskTypes: TaskTypeCoverage[];
  gaps: KnowledgeGapCluster[];
}

interface CacheEnvelope {
  savedAt: number;
  payload: LearningCoverageSnapshot;
}

type LoadState = "idle" | "loading" | "ready" | "error";

/* ------------------------------------------------------------------ */
/* Learning Curve — types                                              */
/* ------------------------------------------------------------------ */

/** One day of the 30-day learning curve. */
export interface LearningCurvePoint {
  /** ISO day, YYYY-MM-DD. */
  day: string;
  /** Total KB entries in the store at the end of this day. */
  entryCount: number;
  /** retrieval_hit tasks / total tasks, in [0, 1]. */
  hitRate: number;
  /** Average tokens consumed per task on this day. */
  avgTokensPerTask: number;
  /** Raw task counts, kept so the tooltip can show denominators. */
  retrievalHits: number;
  totalTasks: number;
  /** Total tokens consumed on this day. */
  totalTokens: number;
}

/** A pattern (cluster) ranked by how often it was reused. */
export interface PatternReuse {
  patternId: string;
  label: string;
  /** Number of tasks that resolved to this pattern. */
  hitCount: number;
  /** Share of all tasks, in [0, 1]. */
  share: number;
}

export interface LearningCurveSnapshot {
  generatedAt: string;
  /** Exactly 30 points, oldest first. */
  series: LearningCurvePoint[];
  /** Top patterns by hit_count, already sorted descending. */
  topPatterns: PatternReuse[];
}

/* ------------------------------------------------------------------ */
/* Weekly digest — types                                               */
/* ------------------------------------------------------------------ */

/** A playbook ranked by how many times it was retrieved during the week. */
export interface DigestPlaybook {
  playbookId: string;
  title: string;
  /** Number of retrievals that returned this playbook. */
  retrievals: number;
  /** Tasks that actually used it, in [0, 1] of retrievals. */
  usedRate: number;
}

/**
 * Repeat-task savings: tokens avoided on tasks served from KB precedent
 * instead of being reasoned about from a cold start.
 */
export interface RepeatTaskSavings {
  /** Tasks whose prompt was seeded from a KB precedent. */
  tasksServedFromKb: number;
  /** Average tokens per task when served from precedent. */
  avgTokensWithKb: number;
  /** Average tokens per task for an equivalent cold start. */
  avgTokensColdStart: number;
  /** (cold - warm) * tasksServedFromKb. */
  tokensSaved: number;
  /** tokensSaved / (avgTokensColdStart * tasksServedFromKb), in [0, 1]. */
  savingsRate: number;
}

export interface WeeklyDigest {
  /** ISO week start the digest covers, YYYY-MM-DD. */
  weekStart: string;
  weekEnd: string;
  generatedAt: string;
  totalTasks: number;
  /** verified_success / total_tasks, in [0, 1]. */
  qualityRate: number;
  /** 95th percentile task latency, in milliseconds. */
  p95LatencyMs: number;
  totalCostUsd:
  /** New KB entries created during the covered week. */
  newKbEntries: number;
  /** Top-3 playbooks by retrieval count. */
  topPlaybooks: DigestPlaybook[];
  repeatSavings: RepeatTaskSavings;
  /** Pre-rendered markdown body, delivered to the weekly channel. */
  markdown: string;
}

/* ------------------------------------------------------------------ */
/* Learning Curve widget — four-panel surface                          */
/* ------------------------------------------------------------------ */

/** One day of the four-panel Learning Curve widget. */
export interface LearningCurveWidgetPoint {
  /** ISO day, YYYY-MM-DD. */
  day: string;
  /** verified_success / total_tasks for the day, in [0, 1]. */
  successRate: number;
  /** kb_hits / total_tasks for the day, in [0, 1]. */
  kb