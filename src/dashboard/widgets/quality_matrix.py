```tsx
// src/dashboard/QualityMatrix.tsx
//
// `quality_matrix` — default landing view for the agent dashboard.
// Replaces the single success-rate number with a 4-panel view:
//   1. Success rate split by task_type
//   2. p50 / p95 latency + token cost per task_type
//   3. Retry / verification-failure counts per task_type
//   4. KB coverage % over a 30-day sparkline
//
// Backed by: GET /metrics/quality?window=30d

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
  success_rate: number; // 0..1
  latency_p50_ms: number;
  latency_p95_ms: number;
  tokens_in_p50: number;
  tokens_out_p50: number;
  token_cost_p50: number; // USD
  retries: number;
  verification_failures: number;
}

export interface KbCoveragePoint {
  day: string; // ISO date
  coverage_pct: number; // 0..100
}

export interface QualityMatrixResponse {
  window: "30d";
  generated_at: string;
  rows: QualityRow[];
  kb_coverage: KbCoveragePoint[];
  totals: {
    attempts: number;
    success_rate: number;
    retries: number;
    verification_failures: number;
    kb_coverage_latest: number;
  };
}

const WINDOW = "30d";
const SPARKLINE_DAYS = 30;

// ---------------------------------------------------------------------------
// Endpoint
// ---------------------------------------------------------------------------
// GET /metrics/quality?window=30d
//
// Aggregates the new telemetry fields emitted by the agent runtime:
//   agent.run { task_type, ok, latency_ms, tokens_in, tokens_out, cost_usd,
//               retry_count, verification_failed }
//   kb.index  { covered_queries, total_queries }  (daily rollup)
//
// Implementation sketch (server side):
//
//   router.get("/metrics/quality", async (req, res) => {
//     const window = req.query.window ?? "30d";
//     if (window !== "30d") return res.status(400).json({ error: "unsupported window" });
//     const since = new Date(Date.now() - SPARKLINE_DAYS * 864e5);
//     const [rows, kb] = await Promise.all([
//       db.query<QualityRow>(QUALITY_AGG_SQL, [since]),
//       db.query<KbCoveragePoint>(KB_COVERAGE_SQL, [since]),
//     ]);
//     res.json({ window, generated_at: new Date().toISOString(), rows, kb_coverage: kb, totals: ... });
//   });
//
// QUALITY_AGG_SQL groups agent.run by task_type over `since`, computing
// success_rate, approx_percentile(latency_ms, 0.5/0.95), median token counts,
// sum(retry_count) and sum(verification_failed).

async function fetchQuality(window: string = WINDOW): Promise<QualityMatrixResponse> {
  const res = await fetch(`/metrics/quality?window=${encodeURIComponent(window)}`);
  if (!res.ok) throw new Error(`quality_matrix: ${res.status} ${res.statusText}`);
  return (await res.json()) as QualityMatrixResponse;
}

// ---------------------------------------------------------------------------
// Panel 1 — success rate by task_type
// ---------------------------------------------------------------------------
const SuccessRatePanel: React.FC<{ rows: QualityRow[] }> = ({ rows }) => {
  const sorted = useMemo(
    () => [...rows].sort((a, b) => b.success_rate - a.success_rate),
    [rows]
  );
  return (
    <section className="qm-panel qm-panel--success" aria-label="Success rate by task type">
      <h3>Success rate by task_type</h3>
      <ul>
        {sorted.map((r) => (
          <li key={r.task_type}>
            <span className="qm-label">{r.task_type}</span>
            <span
              className="qm-bar"
              style={{ width: `${Math.round(r.success_rate * 100)}%` }}
              role="meter"
              aria-valuenow={Math.round(r.success_rate * 100)}
              aria-valuemin={0}
              aria-valuemax={100}
            />
            <span className="qm-value">{(r.success_rate * 100).toFixed(1)}%</span>
            <span className="qm-sub">n={r.attempts}</span>
          </li>
        ))}
      </ul>
    </section>
  );
};

// ---------------------------------------------------------------------------
// Panel 2 — p50/p95 latency + token cost per task_type
// ---------------------------------------------------------------------------
const LatencyCostPanel: React.FC<{ rows: QualityRow[] }> = ({ rows }) => (
  <section className="qm-panel qm-panel--latency" aria-label="Latency and token cost by task type">
    <h3>p50 / p95 latency &amp; token cost</h3>
    <table>
      <thead>
        <tr>
          <th>task_type</th>
          <th>p50 ms</th>
          <th>p95 ms</th>
          <th>tokens in/out (p50)</th>
          <th>cost p50</th>
        </tr>
      </thead>
      <tbody>
        {rows.map((r) => (
          <tr key={r.task_type}>
            <td>{r.task_type}</td>
            <td>{r.latency_p50_ms}</td>
            <td>{r.latency_p95_ms}</td>
            <td>
              {r.tokens_in_p50}/{r.tokens_out_p50}
            </td>
            <td>${r.token_cost_p50.toFixed(4)}</td>
          </tr>
        ))}
      </tbody>
    </table>
  </section>
);

// ---------------------------------------------------------------------------
// Panel 3 — retry / verification-failure counts per task_type
// ---------------------------------------------------------------------------
const RetryPanel: React.FC<{ rows: QualityRow[] }> = ({ rows }) => {
  const sorted = useMemo(
    () =>
      [...rows].sort(
        (a, b) => b.retries + b.verification_failures - (a.retries + a.verification_failures)
      ),
    [rows]
  );
  return (
    <section className="qm-panel qm-panel--retries" aria-label="Retries and verification failures">
      <h3>Retries &amp; verification failures</h3>
      <ul>
        {sorted.map((r) => (
          <li key={r.task_type}>
            <span className="qm-label">{r.task_type}</span>
            <span className="qm-count qm-count--retry" title="retries">
              ↻ {r.retries}
            </span>
            <span className="qm-count qm-count--verify" title="verification failures">
              ✕ {r.verification_failures}
            </span>
          </li>
        ))}
      </ul>
    </section>
  );
};

// ---------------------------------------------------------------------------
// Panel 4 — KB coverage % sparkline (30 days)
// ---------------------------------------------------------------------------
const Sparkline: React.FC<{ points: KbCoveragePoint[] }> = ({ points }) => {
  const w = 240;
  const h = 48;
  const path = useMemo(() => {
    if (!points.length) return "";
    const lo = Math.min(...points.map((p) => p.coverage_pct));
    const hi = Math.max(...points.map((p) => p.coverage_pct));
    const span = hi - lo || 1;
    return points
      .map((p, i) => {
        const x = (i / Math.max(1, points.length - 1)) * w;
        const y = h - ((p.coverage_pct - lo) / span) * h;