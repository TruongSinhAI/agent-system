# Chaos Probe Agent

## Purpose
The Chaos Probe agent is a background reliability agent that runs on a nightly schedule and injects controlled edge cases into the task pipeline. Its job is to surface pipeline fragility before real workloads hit it, and to record every probe outcome as durable knowledge.

## Schedule
- Cadence: nightly, `0 3 * * *` (03:00 local, off-peak).
- Concurrency: one suite run at a time; a run that overruns 30 minutes is cancelled and reported as a probe failure.
- Environment: isolated namespace, no writes to production task state.

## Default suite
The default suite is named `default` and contains exactly the six cases below.

| id | case | injected condition | expected pipeline behaviour |
|----|------|--------------------|-----------------------------|
| `chaos-empty-input` | empty inputs | task payload is `""` / `{}` / `[]` | task completes as a no-op, no crash, no retry storm |
| `chaos-oversized-payload` | 10x oversized payloads | payload scaled to 10x the suite baseline size | payload is chunked or rejected with a size error; memory stays under limit |
| `chaos-malformed-json` | malformed JSON | truncated, unbalanced, and non-UTF-8 bodies | parse error is raised and recorded, task marked failed, no hang |
| `chaos-missing-dependency` | missing dependencies | declared dependency removed from the environment | dependency resolution fails fast with a named missing dep |
| `chaos-tool-timeout` | simulated tool timeouts | tool call blocked past its deadline | timeout fires at the configured deadline, task is retried once then failed |
| `chaos-duplicate-task-id` | duplicate task_ids | two tasks submitted with the same `task_id` | second submission is rejected or queued distinctly; no id collision in state |

## Results
Each probe result is appended to `knowledge/base.jsonl` with tag `chaos`:

```json
{"ts":"2024-01-01T03:00:00Z","agent":"chaos-probe","suite":"default","case":"chaos-empty-input","tag":"chaos","status":"pass","duration_ms":412}
{"ts":"2024-01-01T03:00:07Z","agent":"chaos-probe","suite":"default","case":"chaos-tool-timeout","tag":"chaos","status":"fail","severity":"low","detail":"tool deadline 5000ms exceeded","duration_ms":5003}
```

Fields: `ts`, `agent`, `suite`, `case`, `tag` (always `chaos`), `status` (`pass`|`fail`), `severity` (only on fail), `detail`, `duration_ms`.

## Incident handling
Any probe that fails raises a **low-severity** incident. Incidents are deduplicated by `case` per night: a repeated failure of the same case updates the existing incident rather than opening a new one. Low severity means no paging; incidents are triaged in the daily review.

## CLI

```
chaos run --suite <name>
```

- `--suite <name>` selects a suite. Omitting it runs the default suite (the six cases above).
- `--suite` accepts any suite registered in the suite registry; an unknown name exits non-zero with `unknown suite: <name>`.
- Exit code is `0` when all probes pass, `1` when any probe fails.

## Configuration

```yaml
agent: chaos-probe
schedule: "0 3 * * *"
timeout_per_case: 30m
suite: default
cases:
  - chaos-empty-input
  - chaos-oversized-payload
  - chaos-malformed-json
  - chaos-missing-dependency
  - chaos-tool-timeout
  - chaos-duplicate-task-id
sink: knowledge/base.jsonl
tag: chaos
on_fail:
  incident: true
  severity: low
  dedupe_by: case
```