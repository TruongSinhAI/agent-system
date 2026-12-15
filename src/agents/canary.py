# Synthetic Canary Agent

## Purpose

A synthetic canary agent executes a fixed suite of deterministic golden tasks on a fixed cadence to detect regressions in prompts, rules, routing, and tooling before real traffic is affected. It is the earliest available signal in the quality pipeline and gates promotion.

## Task suite

- 8–12 tasks, one per `task_type`, each with a known expected output.
- Deterministic: fixed inputs, fixed seeds, no network, no clock-dependent output, no LLM sampling variance where avoidable.
- Suite lives in `tests/golden/*.json`, one file per task, containing `task_type`, `input`, `expected_output`, `version`, and `last_updated`.

## Daily canary runner

- A fixed suite of ~20 golden tasks — one per `task_type` — stored in `tests/canary/*.yaml`, each with expected output assertions.
- Executed daily at 03:00, before real traffic begins.
- Each run writes results to `tests/canary/results/<date>.json`.
- Every run diffs against the previous 7 runs to detect regressions in output shape, tool usage, or duration.
- On any regression, an incident is written to `incidents/` and the diff is included in the morning report.

## Execution

- CLI: `canary run` — executes the full golden suite and exits non-zero on any mismatch.
- CLI: `canary run --suite <name>` — runs a named suite (e.g. the daily canary suite) instead of the default golden suite.
- CLI: `canary history --days 30` — prints per-task results and regressions for the last 30 days.
- Cadence: every 30 minutes via scheduler; daily canary suite at 03:00.
- CI hook: `canary run` is a required check on every change to prompts, rules, or agent code.
- Local: `canary run --task <task_type>` for single-task debugging; `canary run --update-golden` to re-baseline after an intentional behavior change (requires review).

## Comparison

- Diff actual vs expected per task; report field-level diffs, not just pass/fail.
- Mismatch classes: `output_mismatch`, `timeout`, `error`, `missing_task`.
- Any mismatch, timeout, or error opens an incident entry in `incidents.md` with timestamp, task type, diff, and suspected change.
- The daily runner additionally compares against the previous 7 runs and flags regressions in output shape, tool usage, and duration.

## Promotion gate

- New prompts and rules cannot be promoted while any canary task is red.
- Gate is green only when the full suite passes.
- Incidents stay open until a canary run is green and the entry is closed with a root cause.

## Reporting

- Canary pass rate is reported alongside the success-rate dashboard.
- Metrics: `canary_pass_rate`, `canary_tasks_total`, `canary_tasks_failed`, `canary_last_green_at`, `canary_mean_time_to_green`.
- Dashboard shows canary pass rate and production success rate on the same axis so divergence is visible.
- The morning report includes any regression diffs surfaced by the daily canary runner.