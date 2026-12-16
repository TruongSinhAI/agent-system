```tsx
/**
 * SystemHealthWidget.tsx
 *
 * 'System Health' dashboard widget.
 *
 * Panels:
 *   1. Throughput sparkline  — tasks/hour over the trailing 24 hours.
 *   2. Latency               — p50 / p95 task latency.
 *   3. Quality histogram     — distribution of quality scores with the
 *                              true-success-rate line overlaid.
 *   4. Knowledge growth      — entries added vs. decayed per day, plus the
 *                              top 5 most-reused patterns.
 *
 * Data source: GET /api/telemetry/summary, which is derived from the existing
 * task log and knowledge store. The widget re-fetches every 60 seconds.
 */

import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";

/* ------------------------------------------------------------------ *
 * Types
 * ------------------------------------------------------------------ */

export interface TelemetrySummary {
  generatedAt: string;
  windowHours: number;
  /** tasks/hour, oldest → newest, length === windowHours */
  throughput: number[];
  latency: {
    p50Ms: number;
    p95Ms: number;
    sampleCount: number;
  };
  quality: {
    binEdges: number[]; // length === bins + 1
    binCounts: number[];
    binTrueSuccessRate: number[]; // 0..1 per bin
    overallTrueSuccessRate: number;
    sampleCount: number;
  };
  knowledge: {
    days: string[]; // ISO date, oldest → newest
    added: number[];
    decayed: number[];
    net: number[];
    totalEntries: number;
    topPatterns: Array<{ patternId: string; label: string; reuseCount: number }>;
  };
}

interface TaskLogRecord {
  id: string;
  startedAt: number; // epoch ms
  durationMs: number;
  qualityScore: number; // 0..1
  trueSuccess: boolean;
  patternId?: string;
}

interface KnowledgeEntry {
  id: string;
  patternId: string;
  label: string;
  createdAt: number; // epoch ms
  decayedAt?: number; // epoch ms
  reuseCount: number;
}

interface TelemetrySources {
  taskLog: {
    all(sinceMs: number): TaskLogRecord[];
  };
  knowledgeStore: {
    all(): KnowledgeEntry[];
  };
}

/* ------------------------------------------------------------------ *
 * Constants
 * ------------------------------------------------------------------ */

const REFRESH_MS = 60_000; // 60s
const WINDOW_HOURS = 24;
const QUALITY_BINS = 10;
const GROWTH_DAYS = 30;
const TOP_PATTERNS = 5;

/* ------------------------------------------------------------------ *
 * Pure helpers
 * ------------------------------------------------------------------ */

export function percentile(values: number[], p: number): number {
  if (values.length === 0) return 0;
  const sorted = [...values].sort((a, b) => a - b);
  const idx = (sorted.length - 1) * p;
  const lo = Math.floor(idx);
  const hi = Math.ceil(idx);
  if (lo === hi) return sorted[lo];
  return sorted[lo] + (sorted[hi] - sorted[lo]) * (idx - lo);
}

function dayKey(ms: number): string {
  return new Date(ms).toISOString().slice(0, 10);
}

function round(n: number, digits = 2): number {
  const f = 10 ** digits;
  return Math.round(n * f) / f;
}

/**
 * Builds the telemetry summary from the task log and knowledge store.
 * Exported so the endpoint and any tests can share one implementation.
 */
export function buildTelemetrySummary(sources: TelemetrySources): TelemetrySummary {
  const now = Date.now();
  const sinceMs = now - WINDOW_HOURS * 3_600_000;

  const tasks = sources.taskLog.all(sinceMs);

  /* 1. throughput: tasks/hour, oldest → newest --------------------- */
  const throughput = new Array(WINDOW_HOURS).fill(0);
  for (const t of tasks) {
    const bucket = Math.floor((t.startedAt - sinceMs) / 3_600_000);
    if (bucket >= 0 && bucket < WINDOW_HOURS) throughput[bucket] += 1;
  }

  /* 2. latency: p50 / p95 ------------------------------------------ */
  const durations = tasks.map((t) => t.durationMs);
  const latency = {
    p50Ms: round(percentile(durations, 0.5), 0),
    p95Ms: round(percentile(durations, 0.95), 0),
    sampleCount: durations.length,
  };

  /* 3. quality histogram + true-success-rate line ------------------ */
  const binCounts = new Array(QUALITY_BINS).fill(0);
  const binSuccess = new Array(QUALITY_BINS).fill(0);
  let trueSuccesses = 0;
  for (const t of tasks) {
    const bin = Math.min(
      QUALITY_BINS - 1,
      Math.max(0, Math.floor(t.qualityScore * QUALITY_BINS)),
    );
    binCounts[