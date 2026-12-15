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
  /** Raw task counts, kept so the tooltip can show denominators. */
  retrievalHits: number;
  totalTasks: number;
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
/* Constants                                                           */
/* ------------------------------------------------------------------ */

/** Length of the learning-curve window, in days. */
const LEARNING_CURVE_DAYS = 30;

/** A run of this many days with no entry-count growth paints a red band. */
const FLAT_BAND_DAYS = 7;

/** How many patterns the caption line lists. */
const TOP_PATTERNS_SHOWN = 5;

const CURVE_WIDTH = 720;
const CURVE_HEIGHT = 220;
const CURVE_PADDING = { top: 16, right: 48, bottom: 28, left: 44 };

const COLORS = {
  entries: "#2f6feb",
  hitRate: "#12a06a",
  flatBand: "#d93a3a",
  grid: "#e3e6ea",
  axis: "#8a9099",
};

/* ------------------------------------------------------------------ */
/* Learning Curve — helpers                                            */
/* ------------------------------------------------------------------ */

/**
 * Length of the trailing run of days whose entry count did not increase.
 * A day counts as flat when `entryCount <= previous entryCount`.
 */
export function flatStreak(series: LearningCurvePoint[]): number {
  if (series.length === 0) return 0;
  let streak = 1;
  for (let i = series.length - 1; i > 0; i--) {
    if (series[i].entryCount <= series[i - 1].entryCount) streak++;
    else break;
  }
  return streak;
}

/** Index of the first day of the trailing flat run, or -1 if not flat. */
export function flatBandStart(series: LearningCurvePoint[]): number {
  const streak = flatStreak(series);
  if (streak < FLAT_BAND_DAYS) return -1;
  return series.length - streak;
}

/** Top `n` patterns by hit_count, descending; ties broken by label. */
export function topPatternsByHitCount(
  patterns: PatternReuse[],
  n: number = TOP_PATTERNS_SHOWN,
): PatternReuse[] {
  return [...patterns]
    .sort((a, b) => b.hitCount - a.hitCount || a.label.localeCompare(b.label))
    .slice(0, n);
}

function scaleX(i: number, len: number): number {
  if (len <= 1) return CURVE_PADDING.left;
  const inner = CURVE_WIDTH - CURVE_PADDING.left - CURVE_PADDING.right;
  return CURVE_PADDING.left + (inner * i) / (len - 1);
}

function scaleY(value: number, max: number): number {
  const inner = CURVE_HEIGHT - CURVE_PADDING.top - CURVE_PADDING.bottom;
  if (max <= 0) return CURVE_PADDING.top + inner;
  return CURVE_PADDING.top + inner - (inner * value) / max;
}

function toPath(points: Array<{ x: number; y: number }>): string {
  return points
    .map((p, i) => `${i === 0 ? "M" : "L"}${p.x.toFixed(2)},${p.y.toFixed(2)}`)
    .join(" ");
}

/* ------------------------------------------------------------------ */
/* Learning Curve — widget                                             */
/* ------------------------------------------------------------------ */

interface LearningCurveWidgetProps {
  snapshot?: LearningCurveSnapshot;
  state?: LoadState;
  onRetry?: () => void;
}

const widgetStyle: CSSProperties = {
  border: "1px solid #e3e6ea",
  borderRadius: 8,
  padding: 16,
  background: "#fff",
};

const captionStyle: CSSProperties = {
  marginTop: 8,
  fontSize: 12,
  color: "#5b6169",
};

/**
 * Two time series over the trailing 30 days: KB entry count (left axis) and
 * retrieval hit rate (right axis, 0–100%). A red band marks the trailing run
 * of days in which the entry count stayed flat for 7+ consecutive days.
 */
export function LearningCurveWidget({
  snapshot,
  state = "idle",
  onRetry,
}: LearningCurveWidgetProps) {
  const series = useMemo(
    () => (snapshot?.series ?? []).slice(-LEARNING_CURVE_DAYS),
    [snapshot],
  );

  const patterns = useMemo(
    () => topPatternsByHitCount(snapshot?.topPatterns ?? []),
    [snapshot],
  );

  const bandStart = useMemo(() => flatBandStart(series), [series]);

  const maxEntries = useMemo(
    () => series.reduce((m, p) => Math.max(m, p.entryCount), 0),
    [series],
  );

  const [hovered, setHovered