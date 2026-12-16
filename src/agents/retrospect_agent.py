# RetrospectAgent

## Schedule

Nightly, cron `0 3 * * *`.

## Behavior

1. Read the last 24h of task records.
2. Group records by `task_type`.
3. For any `task_type` with **>= 5 runs** and **zero KB entries**:
   - Generate a candidate KB entry via a **single LLM call** summarizing the shared steps across those runs.
   - Write the candidate to `knowledge/candidates/` with `status=pending`.
4. Emit a one-line summary to the log:

   ```
   retrospect: N candidates, M unmatched patterns
   ```

   - `N` = number of candidates written this run.
   - `M` = number of patterns that did not match any existing KB entry.

## Retention

Candidates older than **14 days** are auto-discarded.

## CLI

Bulk-promote pending candidates:

```
agentctl learn accept --all
```