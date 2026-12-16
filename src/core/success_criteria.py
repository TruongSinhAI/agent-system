```ts
/**
 * Task outcome evaluation, failure logging, and metrics collection.
 *
 * Outcome model is three-state:
 *   SUCCESS  - task completed, schema valid, all artifacts present,
 *              no tool warnings, latency within 3x p50.
 *   DEGRADED - task completed, but one or more non-fatal conditions held:
 *              output failed schema validation, an expected artifact is
 *              missing, a tool returned a non-fatal warning, or latency
 *              exceeded 3x p50.
 *   FAILED   - task did not complete (error, timeout, fatal tool error).
 *
 * DEGRADED is routed through the same failure logging path as FAILED at
 * half weight (0.5), so it populates the RECENT FAILURES panel and feeds
 * the collector's `degraded_count`.
 */

export type TaskOutcome = 'SUCCESS' | 'DEGRADED' | 'FAILED';

export type DegradationReason =
  | 'SCHEMA_INVALID'
  | 'ARTIFACT_MISSING'
  | 'TOOL_WARNING'
  | 'LATENCY_P50_EXCEEDED';

export const DEGRADED_WEIGHT = 0.5;
export const FAILURE_WEIGHT = 1.0;
export const LATENCY_P50_MULTIPLIER = 3;

export interface TaskObservation {
  completed: boolean;
  fatal?: boolean;
  schemaValid?: boolean;
  expectedArtifacts?: string[];
  presentArtifacts?: string[];
  toolWarnings?: string[];
  latencyMs?: number;
  p50LatencyMs?: number;
}

export interface FailureRecord {
  taskId: string;
  outcome: TaskOutcome;
  weight: number;
  reasons: DegradationReason[];
  detail: string;
  at: number;
}

export interface CollectorCounters {
  success_count: number;
  degraded_count: number;
  failed_count: number;
  weighted_failure_score: number;
}

const RECENT_FAILURES: FailureRecord[] = [];
const RECENT_FAILURES_LIMIT = 50;

const COUNTERS: CollectorCounters = {
  success_count: 0,
  degraded_count: 0,
  failed_count: 0,
  weighted_failure_score: 0,
};

/** Evaluate a completed task into a three-state outcome. */
export function determineOutcome(obs: TaskObservation): {
  outcome: TaskOutcome;
  reasons: DegradationReason[];
} {
  if (!obs.completed || obs.fatal) {
    return { outcome: 'FAILED', reasons: [] };
  }

  const reasons: DegradationReason[] = [];

  if (obs.schemaValid === false) reasons.push('SCHEMA_INVALID');

  const present = new Set(obs.presentArtifacts ?? []);
  for (const artifact of obs.expectedArtifacts ?? []) {
    if (!present.has(artifact)) reasons.push('ARTIFACT_MISSING');
  }

  if ((obs.toolWarnings ?? []).length > 0) reasons.push('TOOL_WARNING');

  const { latencyMs, p50LatencyMs } = obs;
  if (
    typeof latencyMs === 'number' &&
    typeof p50LatencyMs === 'number' &&
    p50LatencyMs > 0 &&
    latencyMs > LATENCY_P50_MULTIPLIER * p50LatencyMs
  ) {
    reasons.push('LATENCY_P50_EXCEEDED');
  }

  return {
    outcome: reasons.length > 0 ? 'DEGRADED' : 'SUCCESS',
    reasons: dedupe(reasons),
  };
}

/**
 * Shared logging path for non-SUCCESS outcomes. DEGRADED enters here at
 * half weight so it appears in RECENT FAILURES without dominating it.
 */
export function logFailure(
  taskId: string,
  outcome: TaskOutcome,
  reasons: DegradationReason[],
  detail: string,
  at: number = Date.now(),
): FailureRecord {
  const weight = outcome === 'DEGRADED' ? DEGRADED_WEIGHT : FAILURE_WEIGHT;

  const record: FailureRecord = { taskId, outcome, weight, reasons, detail, at };
  RECENT_FAILURES.push(record);
  if (RECENT_FAILURES.length > RECENT_FAILURES_LIMIT) {
    RECENT_FAILURES.splice(0, RECENT_FAILURES.length - RECENT_FAILURES_LIMIT);
  }

  COUNTERS.weighted_failure_score += weight;
  if (outcome === 'DEGRADED') COUNTERS.degraded_count += 1;
  else COUNTERS.failed_count += 1;

  return record;
}

/** Record a task observation end-to-end. */
export function recordTask(taskId: string, obs: TaskObservation): TaskOutcome {
  const { outcome, reasons } = determineOutcome(obs);

  if (outcome === 'SUCCESS') {
    COUNTERS.success_count += 1;
    return outcome;
  }

  logFailure(
    taskId,
    outcome,
    reasons,
    outcome === 'DEGRADED'
      ? `degraded: ${reasons.join(', ')}`
      : obs.fatal
        ? 'fatal task error'
        : 'task did not complete',
  );

  return outcome;
}

export function recentFailures(): readonly FailureRecord[] {
  return RECENT_FAILURES;
}

export function collectorCounters(): Readonly<CollectorCounters> {
  return { ...COUNTERS };
}

function dedupe<T>(items: T[]): T[] {
  return Array.from(new Set(items));
}
```