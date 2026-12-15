```tsx
/**
 * SelfImprovementWidget
 * ---------------------------------------------------------------------------
 * Surfaces whether the knowledge-base (KB) <-> task loop is actually improving
 * the system, or quietly rotting.
 *
 * Panels
 *  1. KB Growth          — sparkline of entries added/day (30d) + total + 7d delta
 *  2. Reuse Hit Rate     — % of tasks retrieving a KB entry with similarity > 0.85,
 *                          plus latency/token delta: KB-assisted vs cold tasks
 *  3. Outcome Distribution — stacked bar of the 5 classifier outcome classes,
 *                          near-miss called out in amber
 *  4. Loop Health        — red/amber/green lamp; RED when
 *                          (entriesAddedPerDay === 0) OR (nearMissRate > 10%) OR
 *                          (reuseHitRate < 20%) holds for 7 consecutive days
 *
 * Registration
 *  Registered as the FIRST widget in the dashboard layout and addressable at
 *  /dashboard#self-improvement  (anchor id === widget id).
 */

import React, { useEffect, useMemo, useRef } from 'react';

/* ------------------------------------------------------------------ */
/* 1. Domain types                                                     */
/* ------------------------------------------------------------------ */

/** The five outcome classes emitted by the new classifier. */
export type OutcomeClass =
  | 'success'
  | 'near_miss'
  | 'partial'
  | 'failure'
  | 'escalated';

export const OUTCOME_CLASSES: readonly OutcomeClass[] = [
  'success',
  'near_miss',
  'partial',
  'failure',
  'escalated',
] as const;

export interface KbEntryRecord {
  id: string;
  /** ISO-8601 timestamp of when the entry was written into the KB. */
  createdAt: string;
}

export interface KbRetrieval {
  entryId: string;
  /** Cosine similarity of the retrieved entry against the task query. */
  similarity: number;
}

export interface TaskRecord {
  id: string;
  startedAt: string;
  outcome: OutcomeClass;
  retrievals: KbRetrieval[];
 