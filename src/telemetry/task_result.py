```ts
/**
 * TaskResult schema + persistence.
 *
 * Every task result is persisted — successes, partials, failures, timeouts
 * and refusals alike — to `metrics/tasks.jsonl`, partitioned by day:
 *
 *     metrics/tasks/2025-01-17.jsonl
 *
 * One JSON object per line, append-only, UTF-8, newline terminated.
 */

import { appendFile, mkdir } from "node:fs/promises";
import { join } from "node:path";

/* ------------------------------------------------------------------ */
/* Schema                                                              */
/* ------------------------------------------------------------------ */

export type TaskStatus =
  | "success"   // completed on the primary path
  | "partial"   // completed, but not all requested sub-results present
  | "failed"    // primary path errored out
  | "timeout"   // exceeded the deadline
  | "refused";  // policy / permission / budget refusal, no work attempted

export interface ToolError {
  /** Identifier of the tool that raised the error. */
  tool: string;
  /** Machine-readable error code, e.g. "ECONNRESET", "RATE_LIMITED". */
  code: string;
  /** Human-readable message. */
  message: string;
  /** Whether the error was retried and eventually swallowed. */
  recovered: boolean;
  /** ISO-8601 timestamp of the failure. */
  at: string;
}

export interface RollingWindow {
  /** Median latency over the window, in milliseconds. */
  p50: number;
  /** 95th-percentile latency over the window, in milliseconds. */
  p95: number;
  /** Number of samples currently in the window. */
  n: number;
}

export interface TaskResult {
  /** Correlation id shared by every span of the task. */
  task_id: string;
  /** Terminal status of the task. */
  status: TaskStatus;

  /** Wall-clock duration of the task in milliseconds. */
  latency_ms: number;

  /** Rolling latency percentiles over the trailing window. */
  p50: RollingWindow;
  p95: RollingWindow;

  /** Number of retries attempted for this task (0 if it succeeded first try). */
  retry_count: number;

  /** Errors raised by tools during the task, including recovered ones. */
  tool_errors: ToolError[];

  /** Prompt tokens consumed. */
  tokens_in: number;
  /** Completion tokens emitted. */
  tokens_out: number;

  /**
   * True when the task finished with status "success" or "partial" but only
   * after falling back to a degraded path (cache, cheaper model, reduced
   * tool set, stubbed dependency, ...).
   */
  degraded: boolean;

  /** Which fallback was taken, when `degraded` is true. */
  fallback?: string;

  /** ISO-8601 start timestamp. */
  started_at: string;
  /** ISO-8601 end timestamp. */
  ended_at: string;
}

/* ------------------------------------------------------------------ */
/* Rolling percentile windows                                          */
/* ------------------------------------------------------------------ */

const WINDOW_SAMPLES = 1000;

export class RollingPercentiles {
  private samples: number[] = [];

  constructor(private readonly limit: number = WINDOW_SAMPLES) {}

  record(latencyMs: number): void {
    this.samples.push(latencyMs);
    if (this.samples.length > this.limit) {
      this.samples.splice(0, this.samples.length - this.limit);
    }
  }

  snapshot(): RollingWindow {
    if (this.samples.length === 0) return { p50: 0, p95: 0, n: 0 };
    const sorted = [...this.samples].sort((a, b) => a - b);
    return {
      p50: quantile(sorted, 0.5),
      p95: quantile(sorted, 0.95),
      n: sorted.length,
    };
  }
}

function quantile(sorted: number[], q: number): number {
  if (sorted.length === 0) return 0;
  const pos = (sorted.length - 1) * q;
  const lo = Math.floor(pos);
  const hi = Math.ceil(pos);
  if (lo === hi) return sorted[lo];
  return sorted[lo] + (sorted[hi] - sorted[lo]) * (pos - lo);
}

/* ------------------------------------------------------------------ */
/* Persistence                                                         */
/* ------------------------------------------------------------------ */

const METRICS_DIR = join("metrics");

/** `metrics/tasks/2025-01-17.jsonl` — one partition per UTC day. */
function partitionPath(day: string): string {
  return join(METRICS_DIR, "tasks", `${day}.jsonl`);
}

function utcDay(ts: string): string {
  return ts.slice(0, 10);
}

export async function persistTaskResult(result: TaskResult): Promise<string> {
  const path = partitionPath(utcDay(result.ended_at));
  await mkdir(join(METRICS_DIR, "tasks"), { recursive: true });
  await appendFile(path, JSON.stringify(result) + "\n", "utf8");
  return path;
}
```