# `kb seed` — Bootstrap a Knowledge Base from Existing Artifacts

## Summary

Adds a new CLI command that populates an empty knowledge base from artifacts already
present in the repository or supplied as a URL, so operators do not have to author
entries by hand at onboarding time. The primary source is the last 30 days of task
logs and execution traces: successful task records are clustered by task-type
signature, and one entry is emitted per cluster.

```
kb seed --from <path|url|dir|logs> --mode {docs|logs|tasks} [--days 30] [--min-support 3] [--dry-run] [--max-entries 500]
kb seed --from-failures
```

`--dry-run` writes a reviewable JSONL file and commits nothing. Entries are only
written to `knowledge/entries/` when the operator re-runs without `--dry-run` after
reviewing that file.

`--from-failures` is accepted today and is a deliberate no-op; it activates
automatically once failure records exist in the run-log store (see
[Failure seeding](#failure-seeding)).

## Options

| Flag | Default | Description |
| --- | --- | --- |
| `--from <path\|url\|dir\|logs>` | *(required)* | Source to ingest: a local path, a directory, a fetchable URL, or the historical run-log store. Relative paths are resolved against the repo root. The literal value `logs` selects the historical run-log store. |
| `--mode <mode>` | *(required)* | One of `docs`, `logs`, `tasks`. Selects the extractor and the entry categories permitted. |
| `--days <n>` | `30` | How far back to reach into task logs and execution traces. |
| `--min-support <n>` | `3` | Minimum number of distinct task records a cluster must contain before it is promoted to a durable entry. Clusters below the threshold are reported as `low-support` and dropped. |
| `--dry-run` | off | Extract, chunk, dedupe, cluster, and emit a JSONL preview file. Writes nothing to `knowledge/entries/`. |
| `--max-entries <n>` | `