## Task Outcome Scoring

### 1. Four-state outcome model

Binary pass/fail scoring is retired. Every task execution is classified into exactly one of the following states:

| State | Definition |
|---|---|
| `success_verified` | Task completed within the expected contract **and** completion was independently confirmed (assertion passed, output validated, or downstream check observed the expected effect). |
| `success_unverified` | Task completed and returned no error, but no independent confirmation of the intended effect was obtained. |
| `degraded` | Task reached a completed state, but only via a non-primary path or under abnormal conditions (see §2). |
| `failed` | Task did not reach a completed state, or produced output that violates the task contract. |

Classification precedence (first match wins): `failed` → `degraded` → `success_unverified` → `success_verified`.

### 2. Degradation rules

A task is recorded as `degraded` — **never** as `success` — when any of the following hold:

- **Fallback path invoked.** Any use of a fallback path (retry against an alternate endpoint/provider, cached response substitution, degraded-mode handler, secondary model/tool, or manual override) forces `degraded`, regardless of whether the primary path succeeded on a later attempt.
- **Latency exceeds 2× median.** Task wall-clock duration exceeds 2× the rolling median latency for its task class (7-day rolling median, per-class). Tasks over this threshold are `degraded` even if they ultimately return the correct result.
- **Retries occurred.** One or more retries were consumed during execution.
- **Timeouts observed.** Any internal timeout fired, even if the task recovered and completed.
- **Truncated output.** Output was clipped, partially streamed, size-limited, or otherwise cut short relative to the expected completion signal.

Fallback invocation and latency breach are unconditionally recording conditions: they cannot be overridden, suppressed, or reclassified by task owners.

### 3. KPI treatment

- **Headline success rate** = `success_verified` / (`success_verified` + `degraded` + `failed`).
- **`success_unverified` results are excluded from the headline success-rate KPI** — they are removed from both numerator and denominator of the headline metric and must not be presented as successes.
- `success_unverified` volume is reported separately as **verification coverage**: `success_verified` / (`success_verified` + `success_unverified`). A falling verification coverage figure invalidates comparisons against prior headline success rates.
- `degraded` and `failed` are both reported alongside the headline figure; `degraded` is never folded into the success count.

### 4. Weekly `silent_failure_report`

A `silent_failure_report` is emitted weekly per task class. It lists every task classified as `degraded` during the reporting window along with its root-cause tags.

**Required fields per entry:**
- task identifier and task class
- final outcome state
- root-cause tags (one or more, below)
- observed latency vs. class median, and the ratio
- fallback path invoked, if any
- retry count and timeout count
- truncation indicator
- verification status (`verified` / `unverified`)

**Root-cause tags:**
`fallback_invoked` · `retry_storm` · `latency_outlier` · `timeout` · `truncated_output` · `partial_completion` · `silent_exception` · `degraded_dependency` · `cache_substitution` · `unverified_completion`

**Report semantics:**
- Every entry must carry at least one root-cause tag; untagged degraded tasks are escalated as unattributed silent failures.
- Tasks carrying `fallback_invoked` or `latency_outlier` are listed in a prioritized section at the top of the report.
- The report is the authoritative source for degraded-task review; week-over-week deltas in tag frequency are included.