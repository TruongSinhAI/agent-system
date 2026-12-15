# `kb seed` — Bootstrap a Knowledge Base from Existing Artifacts

## Summary

Adds a new CLI command that populates an empty knowledge base from artifacts already
present in the repository or supplied as a URL, so operators do not have to author
entries by hand at onboarding time. The primary source is the last 30 days of task
logs and execution traces: successful task records are grouped by `task_type`, and
one baseline entry is emitted per distinct `task_type`.

```
kb seed --from <path|url|dir|logs> --mode {docs|logs|tasks} [--days 30] [--min-support 3] [--dry-run] [--max-entries 500]
kb seed --from-failures
kb seed --backfill
```

`--days 30` bounds how far back the task-log scan reaches; `--dry-run` writes a
reviewable JSONL file and commits nothing. Entries are only written to
`knowledge/entries/` when the operator re-runs without `--dry-run` after reviewing
that file.

`--from-failures` is accepted today and is a deliberate no-op; it activates
automatically once failure records exist in the run-log store (see
[Failure seeding](#failure-seeding)).

`--backfill` re-runs the task-log ingestion against a growing log without
duplicating `task_type` entries (see [Backfill](#backfill)).

## Options

| Flag | Default | Description |
| --- | --- | --- |
| `--from <path\|url\|dir\|logs>` | *(required)* | Source to ingest: a local path, a directory, a fetchable URL, or the historical run-log store. Relative paths are resolved against the repo root. The literal value `logs` selects the historical run-log store. |
| `--mode <mode>` | *(required)* | One of `docs`, `logs`, `tasks`. Selects the extractor and the entry categories permitted. |
| `--days <n>` | `30` | How far back to reach into task logs and execution traces. |
| `--min-support <n>` | `3` | Minimum number of distinct task records a cluster must contain before it is promoted to a durable entry. Clusters below the threshold are reported as `low-support` and dropped. |
| `--dry-run` | off | Extract, chunk, dedupe, cluster, and emit a JSONL preview file. Writes nothing to `knowledge/entries/`. |
| `--max-entries <n>` | `500` | Cap on emitted entries per run; the highest-support clusters are kept first. |
| `--backfill` | off | Idempotent re-run of task-log seeding against a growing log. Only `task_type` values with no existing entry are emitted; existing entries are updated in place rather than duplicated. |

## Task-log seeding

When `--mode tasks` is selected against the run-log store, records are grouped by
their `task_type` field. For each distinct `task_type` the run emits one baseline
entry containing:

- the **modal tool sequence** — the most frequently observed ordered tool-call
  sequence for that task type;
- the **median latency** across matching records;
- the **median token cost** across matching records.

After the baseline entries, the run emits **outlier entries** for the top 5% of task
records by latency and by cost, each tagged `kind: outlier` and linked back to its
parent `task_type` entry.

## Summary output and audit file

Each run prints a summary table of entries created per `task_type`, with columns for
record count, baseline entries, outlier entries, and dropped `low-support` clusters.
An audit file is written at `logs/kb_seed_audit.json` recording the source, window,
per-`task_type` counts, emitted entry ids, and whether the run was a dry run.

## Backfill

`kb seed --backfill` re-runs the task-log ingestion idempotently. It reads the
existing `knowledge/entries/` index, skips any `task_type` that already has an
entry, and updates the modal tool sequence, median latency, and median token cost of
existing entries in place so a growing log never produces duplicate entries for the
same task type.