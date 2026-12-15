```tsx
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
/* Constants                                                           */
