# Agent Health Rules

## Summary

Health is no longer a single boolean (`failed_tasks > 0`). A single failed task is
usually recoverable and, on its own, is too noisy to page on. The rule set below
evaluates four independent signals and alerts when **any** of them trips.

```yaml
health:
  evaluate_every: 5m
  window: 14d            # minimum operating age before KB rules activate
  alert_if_any:
    - near_miss_rate
    - p95_duration_drift
    - retry_rate
    - kb_hit_rate

  rules:
    - id: near_miss_rate
      metric: near_misses / total_tasks
      threshold: "> 0.10"
      min_samples: 50

    - id: p95_duration_drift
      metric: p95_duration / mean(p95_duration, trailing=7d)
      threshold: "> 1.40"
      min_samples: 30

    - id: retry_rate
      metric: retries / total_tool_calls
      threshold: "> 0.05"
      min_samples: 100

    - id: kb_hit_rate
      metric: kb_hits / kb_eligible_lookups
      threshold: "< 0.20"
      active_after: 14d
      min_samples: 40
```

## Thresholds, rationale, and actions

### 1. near_miss_rate > 10%

A near miss is a task that completed but only after a correction, a re-plan, or a
recovered error. Above 10% the agent is technically succeeding while burning
extra turns, which shows up as cost and latency long before it shows up as
failure.

**Action:** pull the offending task traces, diff the tool sequence against the
happy path for the same task type, and add a KB gotcha entry naming the exact
step that forced the correction. If the same sequence near-misses three or more
times, promote the gotcha to a tool-level precondition instead of leaving it in
the KB.

### 2. p95 duration rises > 40% over the trailing 7-day mean

The trailing 7-day mean is the baseline because it absorbs weekday/weekend and
load variation without letting a single bad day poison the comparison. 40% is
the point where added latency is user-visible rather than noise; p95 rather than
median because tail regressions come from retries, timeouts, and oversized
contexts, which the median hides.

**Action:** break the tail down by tool and by task type. If the drift is
concentrated in one tool, check for a schema or payload-size change. If it is
spread across tools, suspect the model or provider path and compare against the
previous deploy.

### 3. retry_rate > 5%

Retries are the cheapest available signal that a contract is mismatched: bad
arguments, missing fields, or a tool that is flaky rather than wrong. 5% is
roughly one retry per twenty tool calls, above which retries start to dominate
turn budget.

**Action:** group retries by error class. Validation errors mean the tool schema
or the prompt guidance is wrong, so fix the schema. Timeouts and 5xx mean the
dependency is degraded, so raise the timeout or add a fallback. More than two
retries on the same call in one task means the retry policy is masking a
deterministic bug, so stop retrying that call and surface it.

### 4. knowledge_base hit_rate < 20% after 14 days of operation

The rule is gated on 14 days of operation because a young KB has almost no
coverage and an early low hit rate is expected, not a defect. After two weeks,
under 20% means the KB is not being consulted or not being written to the right
place.

**Action:** split the miss into "never looked up" and "looked up, no match".
Never-looked-up points at retrieval wiring or prompt guidance, so tighten the
lookup instruction. Looked-up-with-no-match points at coverage, so mine recent
near misses and failed tasks for the missing entries.

## Notes

- `min_samples` guards each rule so a low-traffic period cannot trip a rate
  threshold on a handful of tasks.
- The `failed_tasks > 0` condition is retained as a **warning**, not an alert:
  it is logged and counted toward the daily digest, and it escalates to an alert
  only when it exceeds 3 failures in a rolling hour.