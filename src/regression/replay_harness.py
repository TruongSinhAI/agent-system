# Replay Regression Harness

## Overview

`replay` re-executes previously completed tasks against the current build and compares the results with what was recorded at execution time. It is the regression gate for behavioral changes: a build that alters outputs, ordering, formatting, or side-effect payloads shows up as *drift* before it ships.

## CLI

```
replay --sample 20 --from yesterday
```

| Flag | Default | Description |
|---|---|---|
| `--sample N` | all completed tasks in window | Number of completed tasks to sample (deterministic seed per run, recorded in the report). |
| `--from <when>` | `today` | Window start. Accepts `yesterday`, `today`, `7d`, `2025-01-31`, ISO-8601 timestamps. |
| `--to <when>` | now | Window end. |
| `--tag <filter>` | — | Restrict sampling to tasks carrying a KB tag. |
| `--max-drift <pct>` | `10` | Drift rate above which the run fails. |
| `--concurrency N` | `4` | Sandbox workers. |
| `--json` | — | Emit the report JSON to stdout instead of the file only. |
| `--dry-run` | — | Sample and print the selection without re-executing. |

### `replay list`

```
replay list
```

Shows the last 10 runs, newest first:

```
RUN ID      DATE      SAMPLE  PASS  DRIFT  RATE   STATUS
r-20250612a 06-12     20      18    2      10.0%  FAIL
r-20250611a 06-11     20      20    0      0.0%   PASS
r-20250610a 06-10     12      11    1      8.3%   PASS
```

Fields: run id, timestamp, sample size, pass count, drift count, drift rate, and status (`PASS` / `FAIL` / `ERROR`). `--json` emits the same records for scripting.

## Execution model

1. **Sample.** Read the execution log, filter to tasks with status `completed` inside the window, and draw N deterministically (seed = run id) so re-running the same window is comparable.
2. **Sandbox.** Each task is re-executed in an isolated sandbox: fresh working directory, no network unless the task declares it, recorded inputs mounted read-only at their original paths, clock frozen to the original start time.
3. **Recorded inputs.** The input set captured at original execution time (argv, stdin, env allowlist, input files, fixture references) is replayed verbatim. Missing inputs mark the task `SKIPPED`, not `DRIFT`.
4. **Compare.** Output is diffed against the recorded output using the strategy selected by artifact type.

### Diff strategies

| Artifact type | Strategy |
|---|---|
| JSON | Structural diff: parse both, compare semantically. Key order ignored; numeric tolerance `1e-9`; arrays compared element-wise unless the task declares `order_sensitive`. |
| CSV | Structural diff: header schema compared exactly, rows compared as sets unless `order_sensitive`, cell values compared as strings with numeric coercion for typed columns. |
| Binary | Hash comparison: SHA-256 over the full artifact. Any mismatch is drift with no partial detail. |
| Text / other | Line diff, reported as context in the summary. |

## Outputs

### `reports/replay_<date>.json`

```json
{
  "run_id": "r-20250612a",
  "started_at": "2025-06-12T09:00:00Z",
  "finished_at": "2025-06-12T09:04:31Z",
  "window": { "from": "yesterday", "to": "now" },
  "sample": 20,
  "seed": 884213,
  "max_drift_pct": 10,
  "pass": 18,
  "drift": 2,
  "skipped": 0,
  "drift_rate_pct": 10.0,
  "status": "FAIL",
  "events": [
    {
      "task_id": "t-7712",
      "kind": "drift",
      "strategy": "json",
      "diff": { "path": "$.rows[3].score", "recorded": 0.412, "actual": 0.398 }
    }
  ]
}
```

### Markdown summary

`reports/replay_<date>.md` — run header (window, sample, seed, status), pass/drift/skipped counts, drift rate against the threshold, then one section per drift event with task id, diff strategy, and the diff detail (or hash pair for binaries). Skipped tasks are listed with the reason.

## Failure and KB integration

- The run exits non-zero when `drift_rate_pct > max_drift_pct` (default 10%). `ERROR` runs (sandbox failure, unreadable log) also exit non-zero and are reported separately from drift.
- Every drift event is appended to the knowledge base as an entry tagged `drift`, carrying task id, run id, diff strategy, and the diff detail. Tagged entries surface in `kb distill`, so recurring drift across runs aggregates into a single distilled note rather than N isolated records.
- Pass events are not written to the KB; they are counted in the report only.

## Notes

- Sampling is deterministic per run id, so `replay --sample 20 --from yesterday` twice on the same day compares the same task set.
- Drift rate is `drift / (pass + drift)`; skipped tasks are excluded from the denominator.
- Sandbox re-execution never writes to the production execution log; only the report files and KB entries are produced.