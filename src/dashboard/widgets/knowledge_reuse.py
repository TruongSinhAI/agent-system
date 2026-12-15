```tsx
/**
 * KnowledgeReuseDashboard.tsx
 *
 * "Knowledge Reuse" dashboard widget.
 *
 * Three panels:
 *   1. Knowledge Coverage  — % of today's tasks whose semantic signature matched
 *                            an existing KB playbook (i.e. the cache-hit rate).
 *   2. Reuse Savings       — cumulative tokens + wall-clock saved by playbook
 *                            replay instead of fresh execution:
 *                              sum(playbook_hits * (baseline_cost - replayed_cost))
 *   3. Growth Sparkline    — 7-day trend of new vs. reused patterns.
 *
 * Alert state: coverage pinned at 0% while task volume exceeds 50/day.
 */

import React, { useMemo } from "react";

/* -------------------------------------------------------------------------- */
/* Types                                                                      */
/* -------------------------------------------------------------------------- */

export interface CostProfile {
  /** Tokens consumed by the task. */
  tokens: number;
  /** Wall-clock time consumed by the task, in milliseconds. */
  wallClockMs: number;
}

export interface TaskRecord {
  id: string;
  /** ISO-8601 timestamp of task completion. */
  completedAt: string;
  /** Embedding-bucket hash used to look up a KB playbook. */
  semanticSignature: string;
  /** What fresh (un-replayed) execution would have cost. */
  baselineCost: CostProfile;
  /** What the playbook replay actually cost. Undefined when no hit. */
  replayedCost?: CostProfile;
  /** True when the semantic signature resolved to an existing KB playbook. */
  playbookHit: boolean;
  /** True when the signature produced a pattern not previously in the KB. */
  isNewPattern: boolean;
}

export interface DailyKnowledgeBucket {
  /** YYYY-MM-DD */
  day: string;
  tasks: number;
  cacheHits: number;
  newPatterns: number;
  reusedPatterns: number;
}

export interface CoveragePanel {
  totalTasks: number;
  cacheHits: number;
  /** 0..1 — cache-hit rate over today's tasks. */
  coverage: number;
  /** 0..100 — display-ready percentage. */
  coveragePct: number;
  previousCoveragePct: number | null;
  deltaPct: number | null;
}

export interface ReuseSavingsPanel {
  /** Total savings across hit tasks: sum(baseline - replayed). */
  tokensSaved: number;
  wallClockMsSaved: number;
  /** Number of hit tasks the savings were derived from. */
  playbookHits: number;
  /** Fresh-execution equivalent, for context. */
  baselineTokens: number;
  baselineWallClockMs: number;
  /** tokensSaved / baselineTokens, 0..1. */
  tokenEfficiencyPct: number;
}

export interface SparklinePoint {
  day: string;
  newPatterns: number;
  reusedPatterns: number;
}

export interface GrowthSparklinePanel {
  points: SparklinePoint[];
  newTotal: number;
  reusedTotal: number;
  /** Trend of reused patterns, -1 (declining) | 0 | 1 (rising). */
  reuseTrend: -1 | 0 | 1;
}

export interface KnowledgeReuseAlert {
  active: boolean;
  severity: "ok" | "red";
  message: string;
  coveragePct: number;
  taskVolume: number;
  threshold: number;
}

export interface KnowledgeReuseModel {
  coverage: CoveragePanel;
  savings: ReuseSavingsPanel;
  growth: GrowthSparklinePanel;
  alert: KnowledgeReuseAlert;
}

export interface KnowledgeReuseDashboardProps {
  tasks: TaskRecord[];
  /** Trailing buckets, oldest first. Today is appended automatically if absent. */
  history?: DailyKnowledgeBucket[];
  /** Days to render in the sparkline. Default 7. */
  sparklineDays?: number;
  /** Task volume per day above which 0% coverage is considered a red alert. */
  volumeThreshold?: number;
  onSelectDay?: (day: string) => void;
  onOpenPlaybook?: (signature: string) => void;
}

/* -------------------------------------------------------------------------- */
/* Constants / helpers                                                        */
/* -------------------------------------------------------------------------- */

export const DEFAULT_SPARKLINE_DAYS = 7;
export const DEFAULT_VOLUME_THRESHOLD = 50;

const EMPTY_COST: CostProfile = { tokens: 0, wallClockMs: 0 };

/** ISO date (YYYY-MM-DD) in local time. */
function dayKey(iso: string): string {
  const d = new Date(iso);
  const m = `${d.getMonth() + 1}`.padStart(2, "0");
  const day = `${d.getDate()}`.padStart(2, "0");
  return `${d.getFullYear()}-${m}-${day}`;
}

function shiftDay(key: string, deltaDays: number): string {
  const [y, m, d] = key.split("-").map(Number);
  const dt = new Date(y, m - 1, d);
  dt.setDate(dt.getDate() + deltaDays);
  const mm = `${dt.getMonth() + 1}`.padStart(2, "0");
  const dd = `${dt.getDate()}`.padStart(2, "0");
  return `${dt.getFullYear()}-${mm}-${dd}`;
}

export function formatTokens(n: number): string {
  const abs = Math.abs(n);
  if (abs >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`;
  if (abs >= 1_000) return `${(n / 1_000).toFixed(1)}k`;
  return `${Math.round(n)}`;
}

export function formatDuration(ms: number): string {
  const totalSec = Math.round(ms / 1000);
  if (totalSec >= 3600) {
    const h = Math.floor(totalSec / 3600);
    const m = Math.floor((totalSec % 3600) / 60);
    return `${h}h ${m