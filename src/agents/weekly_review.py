# Improvement Review Agent

## Overview

`review` is a scheduled agent that periodically inspects the repository's own telemetry and proposes concrete improvements to the agent system itself. Proposals are never applied automatically: they are ranked, stored, and promoted only by explicit human action.

## Schedule

| Field | Value |
| --- | --- |
| Agent | `review` |
| Cron | `0 6 * * 1` (Monday 06:00) |
| Timezone | local repository timezone |
| Mode | read-only analysis; writes only to `proposals/` |

## Inputs

1. `metrics/daily/*.jsonl` — one JSON object per line, keyed by `date` (`YYYY-MM-DD`). Fields consumed: `task_id`, `status`, `duration_ms`, `tool_calls`, `retries`, `error`, `tokens_in`, `tokens_out`.
2. Task logs for the last 7 days — resolved as the 7 calendar days ending the day before the run (Monday 06:00 run ⇒ Sunday through the preceding Monday). Logs are read newest-first and truncated at the first day with no entries.

Missing or malformed input files are skipped and recorded in the run summary under `skipped_inputs`; a run never fails on absent telemetry.

## Output

`proposals/improvement_candidates.json` — overwritten on each run.

```json
{
  "generated_at": "2024-01-08T06:00:00Z",
  "window": { "from": "2024-01-01", "to": "2024-01-07" },
  "candidates": [
    {
      "id": 1,
      "type": "prompt",
      "target_file": "agents/coder/prompt.md",
      "change": "Add an explicit 'verify before declaring done' step to the closing checklist.",
      "reason": "18 of 41 coder tasks retried the same edit after a failed test run.",
      "evidence": ["t-1041", "t-1044", "t-1052", "t-1063", "t-1071"],
      "expected_impact": "Reduce coder retries by an estimated 30%.",
      "score": 0.82,
      "status": "proposed"
    }
  ]
}
```

### Candidate schema

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `type` | enum | yes | `prompt`, `tool`, `schedule`, `config`, `docs` |
| `target_file` | string | yes | Repository-relative path the change would touch |
| `change` | string | yes | Single-sentence description of the proposed edit |
| `reason` | string | yes | Why the change is warranted, grounded in the window's data |
| `evidence` | string[] | yes | Task ids supporting the candidate; empty only when derived from metrics alone |
| `expected_impact` | string | yes | Qualitative or quantified expectation |
| `score` | number | no | 0–1 ranking value; higher ranks first |
| `status` | enum | no | `proposed`, `backlogged`, `dismissed` |

At most **5** candidates are emitted per run. Ties on `score` are broken by number of evidence task ids, then by candidate `type` in the order above.

## CLI

### Promote a candidate

```
review apply --id <n>
```

Appends the candidate to the improvement backlog, sets its `status` to `backlogged`, and leaves the candidate in `proposals/improvement_candidates.json` for audit. Applying an id that is absent or already `backlogged` is a no-op that exits non-zero with `already applied` or `unknown id`.

### Dismiss a candidate

```
review dismiss --id <n> --reason "<text>"
```

Sets `status` to `dismissed` and records `{id, reason, dismissed_at}` in `proposals/dismissed.json`.

### Re-proposal guard

On each run, candidates whose `type` + `target_file` + normalized `change` match an entry in `proposals/dismissed.json` are suppressed and will not be re-proposed. Dismissed entries are retained indefinitely; a candidate may only reappear if its `change` text differs beyond normalization.

## Invariants

- The agent never edits `target_file` itself; only `review apply` moves work into the backlog.
- `evidence` ids must resolve to task logs inside the declared `window`.
- A run with zero qualifying signals writes an empty `candidates` array rather than omitting the file.