```tsx
// src/dashboard/QualityMatrix.tsx
//
// `quality_matrix` — default landing view for the agent dashboard.
//
// Success rate saturated at 100% across every task_type, so the single
// headline number was removed and replaced with four per-task_type
// dimensions:
//   1. p50 / p95 latency
//   2. token cost per task
//   3. retry / repair count
//   4. tool-call count
// plus a cost-vs-latency scatter (bubble size = volume) with a red band for
// outliers beyond 2x the type median, and a 'silent no-op' counter for tasks
// that returned success with zero tool calls and zero output bytes.
//
// Backed by: GET /metrics/quality?window=30d
// Collector: src/metrics/collectors.py :: QualityMatrixCollector

import React, { useEffect, useMemo, useState } from "react";

export type TaskType =
  | "code_gen"
  | "code_review"
  | "refactor"
  | "test_gen"
  | "doc_gen"
  | "retrieval_qa"
  | "tool_orchestration";

export interface QualityRow {
  task_type: TaskType;
  attempts: number;
  successes: number;
  success_rate: number; // 0..1 — saturated, no longer the headline metric
  latency_p50_ms: number;
  latency_p95_ms: number;
  tokens_in_p50: number;
  tokens_out_p50: number;
  token_cost_p50: number; // USD
  retries: number;
  repairs: number; // repair passes applied after a verification failure
  verification_failures: number;
  tool_calls_p50: number; // median tool calls per task
  tool_calls_total: number;
  output_bytes_p50: number; // median bytes of emitted output
  silent_no_ops: number; // ok=true && tool_calls=0 && output_bytes=0
}

export interface KbCoveragePoint {
  day: string; // ISO date
  coverage_pct: number; // 0..100
}

export interface QualityMatrixResponse {
  window: "30d";
 