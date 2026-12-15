```tsx
/**
 * ConfidenceTrendWidget
 * =====================
 * Dashboard widget rendering:
 *   - a 7-day sparkline of the verified vs. unverified task ratio
 *   - KPI tile 1: Success Rate (verified only)
 *   - KPI tile 2: Knowledge Hit Rate (% of tasks that matched a cached entry
 *                 before execution)
 *   - KPI tile 3: Median Tokens / Duration per Category, week-over-week delta
 *
 * Data source: the run log. The widget re-reads and re-aggregates every 60s.
 *
 * NOTE ON INTEGRATION: the two symbols imported below (`DashboardRegistry`,
 * `readRunLog`) are the existing dashboard layout registry and run-log reader.
 * If your names differ, adjust the imports in the marked block near the top —
 * everything else in this file is self-contained.
 */

import * as React from "react";

// ---------------------------------------------------------------------------
// Integration points (adjust to match the actual module paths / API names)
// ---------------------------------------------------------------------------
import { registerDashboardWidget } from "../dashboard/registry";
import { readRunLog } from "../dashboard/runLog";

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

export interface RunLogEntry {
  id: string;
  /** ISO string, epoch ms, or Date. */
  timestamp: string | number | Date;
  category: string;
  /** True when the task result was verified. */
  verified: boolean;
  /** True when the task completed successfully. */
  success: boolean;
  /** Tokens consumed by the task. */
  tokens: number;
  /** Wall-clock execution time in milliseconds. */
  durationMs: number;
  /** True when a cached knowledge entry matched before execution. */
  knowledgeHit: boolean;
}

export interface TrendBucket {
  /** Start-of-day timestamp (ms) for the bucket. */
  dayStart: number;
  verified: number;
  unverified: number;
  /** verified / (verified + unverified); 0 when the bucket is empty. */
  verifiedRatio: number;
  total: number;
}

export interface CategoryMedian {
  category: string;
  currentTokens: number;