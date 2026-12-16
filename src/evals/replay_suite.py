# evals replay — Regression Replay Harness

## Purpose

Replay real task inputs captured in the run log against the current prompt/rule set, so that prompt or rule changes cannot silently regress behaviour that was previously correct.

## Command

```
evals replay --from 2025-01-01 --sample 50
```

| Flag | Meaning |
| --- | --- |
| `--from <date>` | Only sample run-log entries with `timestamp >= <date>`. |
| `--to <date>` | Optional upper bound on the sampling window. |
| `--sample <n>` | Sample at most `n` real task inputs (default: all in window). |
| `--fail-on-regression` | Exit non-zero if any golden case regresses. Used by CI. |
| `--promote` | Add any newly-observed high-value task shape as a permanent case. |
| `--sandbox <dir>` | Isolated working directory for re-execution (default: `.evals/sandbox`). |
| `--rules <path>` | Override the prompt/rule set under test. |

## Pipeline

1. **Sample.** Read the run log, filter to the `--from`/`--to` window, and draw up to `--sample` real task inputs. Sampling is deterministic for a given seed so runs are reproducible.
2. **Freeze.** Write each sampled input as a golden case in `evals/cases/*.yaml`, recording:
   - the original task input,
   - the **expected tool sequence** (ordered list of tool names and the arguments that mattered),
   - the **expected terminal state** (final status, artifacts produced, and any asserted side effects).
3. **Re-execute.** Run each frozen case in a sandbox against the current prompt/rule set, with network and filesystem writes confined to the sandbox.
4. **Diff.** Compare observed tool sequence and terminal state against the expected values. Report per-case diffs: missing tools, extra tools, reordered tools, argument drift, and terminal-state mismatch.

## CI wiring

```
evals replay --from 2025-01-01 --sample 50 --fail-on-regression
```

Non-zero exit on any regression. The job fails the build and emits the diff report as an artifact.

## `--promote`

During a sampling pass, task shapes that are not yet represented in `evals/cases/` are scored for value (frequency in the log, tool-chain depth, failure history). Shapes crossing the high-value threshold are added as permanent cases by `--promote`, so the golden set grows with real usage instead of being curated by hand. Promotion is additive; it never rewrites or deletes an existing case.

## Case file shape

```yaml
id: 2025-03-14-replay-0042
source: run-log
frozen: 2025-03-14
input: |
  <original task input>
expected:
  tool_sequence:
    - read_file
    - grep
    - write_file
  terminal_state:
    status: success
    artifacts: [out/report.md]
```