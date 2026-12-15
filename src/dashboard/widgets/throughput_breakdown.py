```tsx
/**
 * Throughput & Latency Breakdown dashboard widget.
 *
 * Replaces the previous single-number ("tasks/hr") view with a multi-panel
 * breakdown:
 *   1. Latency percentiles (p50 / p95 / p99) per task type
 *   2. 7-day task-volume sparkline (steady load vs. bursts)
 *   3. Stacked bar of outcome states (success / unverified / failed)
 *      — renders a graceful placeholder until the verifier lands
 *   4. "Top 5 slowest task types" table
 *   5. KB growth line chart overlaid with task volume (learning velocity)
 *
 * Telemetry: per-task duration and task_type are now persisted on every
 * task transition. The store is append-friendly and degrades to in-memory
 * when localStorage / IndexedDB is unavailable.
 */

import * as React from "react";

// ---------------------------------------------------------------------------
// Telemetry store
// ---------------------------------------------------------------------------

export type TaskOutcome = "success" | "unverified" | "failed";

export interface TaskRecord {
  /** Stable task id. */
  id: string;
  /** Coarse classification used for grouping / percentiles. */
  task_type: string;
  /** Wall-clock duration in milliseconds. */
  duration_ms: number;
  /** Outcome. Defaults to "unverified" until the verifier lands. */
  outcome: TaskOutcome;
  /** Epoch millis of task completion. */
  ts: number;
  /** True when the verifier has actually adjudicated this task. */
  verified: boolean;
}

export interface TelemetryStore {
  append(record: TaskRecord): void;
  range(sinceMs: number): TaskRecord[];
  size(): number;
}

const STORAGE_KEY = "kb.telemetry.tasks.v1";
const MAX_RECORDS = 50_000;

/** Verifier feature flag — flip once the verifier ships. */
export const VERIFIER_ENABLED: boolean = false;

class InMemoryStore implements TelemetryStore {
  private records: TaskRecord[] = [];
  append(record: TaskRecord): void {
    this.records.push(record);
    if (this.records.length > MAX_RECORDS) {
      this.records.splice(0, this.records.length - MAX_RECORDS);
    }
  }
  range(sinceMs: number): TaskRecord[] {
    return this.records.filter((r) => r.ts >= sinceMs);
  }
  size(): number {
    return this.records.length;
  }
}

class PersistedStore extends InMemoryStore {
  constructor() {
    super();
    try {
      const raw = localStorage.getItem(STORAGE_KEY);
      if (raw) {
        const parsed = JSON.parse(raw);
        if (Array.isArray(parsed)) {
          for (const r of parsed) this.hydrate(r);
        }
      }
    } catch {
      /* corrupt or unavailable storage — stay in memory */
    }
  }

  /** Back-fill fields that older payloads may be missing. */
  private hydrate(r: Partial<TaskRecord>): void {
    if (!r || typeof r.id !== "string") return;
    this.append({
      id: r.id,
      task_type: typeof r.task_type === "string" ? r.task_type : "unknown",
      duration_ms: typeof r.duration_ms === "number" ? r.duration_ms : 0,
      outcome: isOutcome(r.outcome) ? r.outcome : "unverified",
      ts: typeof r.ts === "number" ? r.ts : Date.now(),
      verified: typeof r.verified === "boolean" ? r.verified : false,
    });
  }

  append(record: TaskRecord): void {
    super.append(record);
    try {
      const all = this.range(0);
      localStorage.setItem(
        STORAGE_KEY,
        JSON.stringify(all.slice(-MAX_RECORDS)),
      );
    } catch {
      /* quota exceeded — memory copy is still authoritative for the UI */
    }
  }
}

function isOutcome(v: unknown): v is TaskOutcome {
  return v === "success" || v === "unverified" || v === "failed";
}

let store: TelemetryStore | null = null;
function telemetry(): TelemetryStore {
  if (!store) {
    store =
      typeof localStorage !== "undefined" ? new PersistedStore() : new InMemoryStore();
  }
  return store;
}

/**
 * Record a completed task. Call this from the task runner on completion;
 * duration_ms and task_type are required so the breakdown widget can group.
 */
export function recordTaskCompletion(input: {
  id: string;
  task_type: string;
  duration_ms: number;
  outcome?: TaskOutcome;
  verified?: boolean;
}): void {
  telemetry().append({
    id: input.id,
    task_type: input.task_type || "unknown",
    duration_ms: Math.max(0, input.duration_ms),
    outcome: input.outcome ?? (VERIFIER_ENABLED ? "unverified" : "unverified"),
    ts: Date.now(),
    verified: input.verified ?? false,
  });
}

// ---------------------------------------------------------------------------
// Aggregation helpers
// ---------------------------------------------------------------------------

export interface Percentiles {
  p50: number;
  p95: number;
  p99: number;
}

export function percentile(sorted: number[], p: number): number {
  if (sorted.length === 0) return 0;
  const idx = Math.min(
    sorted.length - 1,
    Math.max(0, Math.ceil((p / 100) * sorted.length) - 1),
  );
  return sorted[idx];
}

export function percentilesOf(values: number[]): Percentiles {
  const sorted = [...values].sort((a, b) => a - b);
  return {
    p50: percentile(sorted, 50),
    p95: percentile(sorted, 95),
    p99: percentile(sorted, 99),
  };
}

export interface TypeBreakdown {
  task_type: string;
  count: number;
  p50: number;
  p95: number;
  p99: number;
  max: number;
}

export function breakdownByType(records: TaskRecord[]): TypeBreakdown[] {
  const buckets = new Map<string, number[]>();
  for (const r of records) {
    const arr = buckets.get(r.task_type);
    if (arr) arr.push(r.duration_ms);
    else buckets.set(r.task_type, [r.duration_ms]);
  }
  return [...buckets.entries()]
    .map(([task_type, durations]) => {
      const p = percentilesOf(durations);
      return {
        task_type,
        count: durations.length,
        ...p,
        max: durations.length ? Math.max(...durations) : 0,
      };
    })
    .sort((a, b) => b.p95 - a.p95);
}

export interface DailyVolume {
  dayStart: number;
  count: number;
}

export function dailyVolume(records: TaskRecord[], days = 7): DailyVolume[] {
  const now = new Date();
  now.setHours(23, 59, 59, 999);
  const out: DailyVolume[] = [];
  for (let i = days - 1; i >= 0; i--) {
    const d = new Date(now);
    d.setDate(now.getDate() - i);
    d.setHours(0, 0, 0, 0);
    const start = d.getTime();
    const end = start + 86_400_000;
    out.push({
      dayStart: start,
      count: records.filter((r) => r.ts >= start && r.ts < end).length,
    });
  }
  return out;
}

export interface OutcomeCounts {
  success: number;
  unverified: number;
  failed: number;
}

export function outcomeCounts(records: TaskRecord[]): OutcomeCounts {
  const c: OutcomeCounts = { success: 0, unverified: 0, failed: 0 };
  for (const r of records) c[r.outcome] += 1;
  return c;
}