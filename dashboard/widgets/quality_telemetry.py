/**
 * Quality & Cost Dashboard Widget
 * -------------------------------
 * Replaces the single success-rate tile. Four series are rendered over a
 * selectable 7- or 30-day window, each with its own sparkline:
 *   1. p50 / p95 task duration per task_type
 *   2. Tokens + cost per task
 *   3. Mean self-reported confidence
 *   4. "Silent failure" proxy — tasks with confidence < 0.7 or that were
 *      retried / edited within 60s of completion
 *
 * A per-task-type breakdown table (sorted by cost) sits underneath.
 */

import React, { useMemo, useState } from 'react';

/* ------------------------------------------------------------------ */
/* Types                                                               */
/* ------------------------------------------------------------------ */

export type TaskType =
  | 'extraction'
  | 'summarization'
  | 'code_generation'
  | 'classification'
  | 'retrieval'
  | 'verification'
  | string;

export interface TaskRecord {
  task_id: string;
  task_type: TaskType;
  started_at: string; // ISO-8601
  completed_at: string; // ISO-8601
  duration_ms: number;
  attempts: number; // 1 == first attempt succeeded
  repairs: number; // repair loops before success
  tokens_in: number;
  tokens_out: number;
  cost_usd: number;
  succeeded: boolean;
  verification_score: number; // 0..1
  confidence: number; // 0..1, self-reported by the agent
  edited_at?: string | null; // ISO-8601, human edit after completion
}

export type WindowDays = 7 | 30;

export interface QualityCostProps {
  tasks: TaskRecord[];
  /** 7 or 30 day window. Defaults to 7. */
  windowDays?: WindowDays;
  /** Tasks below this confidence count as silent failures. Defaults to 0.7. */
  confidenceThreshold?: number;
  /** Edit/retry window after completion, in ms. Defaults to 60_000. */
  editWindowMs?: number;
  onInspectTask?: (taskId: string) => void;
}

interface DaySlice {
  day: string; // YYYY-MM-DD
  tasks: TaskRecord[];
}

interface TypeBreakdown {
  task_type: TaskType;
  count: number;
  p50: number;
  p95: number;
  avgTokens: number;
  avgCost: number;
  totalCost: number;
  meanConfidence: number;
  silentFailures: number;
}

/* ------------------------------------------------------------------ */
/* Helpers                                                             */
/* ------------------------------------------------------------------ */

const DEFAULT_WINDOW: WindowDays = 7;
const CONFIDENCE_THRESHOLD = 0.7;
const EDIT_WINDOW_MS = 60_000;

const dayKey = (iso: string): string => iso.slice(0, 10);

const lastNDays = (n: number): string[] => {
  const out: string[] = [];
  const now = new Date();
  for (let i = n - 1; i >= 0; i--) {
    const d = new Date(now.getTime() - i * 86_400_000);
    out.push(d.toISOString().slice(0, 10));
  }
  return out;
};

const quantile = (sorted: number[], q: number): number => {
  if (sorted.length === 0) return 0;
  const pos = (sorted.length - 1) * q;
  const lo = Math.floor(pos);
  const hi = Math.ceil(pos);
  if (lo === hi) return sorted[lo];
  return sorted[lo] + (sorted[hi] - sorted[lo]) * (pos - lo);
};

const p50 = (xs: number[]): number => quantile([...xs].sort((a, b) => a - b), 0.5);
const p95 = (xs: number[]): number => quantile([...xs].sort((a, b) => a - b), 0.95);

const mean = (xs: number[]): number =>
  xs.length === 0 ? 0 : xs.reduce((a, b) => a + b, 0) / xs.length;

const tokensOf = (t: TaskRecord): number => t.tokens_in + t.tokens_out;

/**
 * Silent-failure proxy: the task claimed success but the agent was not
 * confident, or a human retried / edited it almost immediately.
 */
const isSilentFailure = (
  t: TaskRecord,
  confidenceThreshold: number,
  editWindowMs: number,
): boolean => {
  if (t.confidence < confidenceThreshold) return true;
  if (!t.edited_at) return false;
  const delta = new Date(t.edited_at).getTime() - new Date(t.completed_at).getTime();
  return delta >= 0 && delta <= editWindowMs;
};

const fmtMs = (ms: number): string =>
  ms >= 1000 ? `${(ms / 1000).toFixed(2)}s` : `${Math.round(ms)}ms`;

const fmtUsd = (usd: number): string => `$${usd.toFixed(4)}`;

/* ------------------------------------------------------------------ */
/* Sparkline                                                           */
/* ------------------------------------------------------------------ */

const Sparkline: React.FC<{
  values: number[];
  width?: number;
  height?: number;
  stroke?: string;
  label?: string;
}> = ({ values, width = 120, height = 24, stroke = '#4c8bf5', label = 'trend' }) => {
  const path = useMemo(() => {
    if (values.length < 2) return '';
   