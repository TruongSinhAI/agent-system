# `kb seed` — Bootstrap a Knowledge Base from Existing Artifacts

## Summary

Adds a new CLI command that populates an empty knowledge base from artifacts already
present in the repository or supplied as a URL, so operators do not have to author
entries by hand at onboarding time. The primary source is the task execution log:
the last 30 days of task records are streamed, normalized into signatures, grouped
and counted, and every repeated pattern is written out as a canonical `playbook`
entry.

```
kb seed --from <path|url|dir|logs> --mode {docs|logs|tasks} [--since 30d] [--min-occurrences 3] [--dry-run] [--max-entries 500]
kb seed --from-failures
kb seed --backfill
```

`--since 30d` bounds how far back the task-log scan reaches; `--dry-run` writes a
reviewable JSONL file and commits nothing. Playbook entries are only written to
`knowledge/playbooks/` when the operator re-runs without `--dry-run` after reviewing
that file.

`--from-failures` is accepted today and is a deliberate no-op; it activates
automatically once failure records exist in the run-log store (see
[Failure seeding](#failure-seeding)).

`--backfill` re-runs the task-log ingestion against a growing log without
duplicating signatures (see [Backfill](#backfill)).

## Options

| Flag | Default | Description |
| --- | --- | --- |
| `--from <path\|url\|dir\|logs>` | *(required)* | Source to ingest: a local path, a directory, a fetchable URL, or the historical run-log store. Relative paths are resolved against the repo root. The literal value `logs` selects the historical run-log store. |
| `--mode <mode>` | *(required)* | One of `docs`, `logs`, `tasks`. Selects the extractor and the entry categories permitted. |
| `--since <duration>` | `30d` | How far back to reach into the task execution log and execution traces. Accepts `Nd` (days), `Nh` (hours), or `Nm` (months). |
| `--min-occurrences <n>` | `3` | Minimum number of task records a signature must occur in before it is promoted to a durable `playbook` entry. Signatures below the threshold are reported as `low-support` and dropped. |
| `--dry-run` | off | Stream, normalize, group, count, and emit a JSONL preview file. Writes nothing to `knowledge/playbooks/`. |
| `--max-entries <n>` | `500` | Cap on emitted entries per run; the highest-occurrence signatures are kept first. |
| `--backfill` | off | Idempotent re-run of task-log seeding against a growing log. Only signatures with no existing playbook are emitted; existing playbooks are updated in place rather than duplicated. |

## How task-log mining works

When `--mode tasks` is selected against the run-log store, the run proceeds in four
steps:

1. **Stream the task log.** Records are read as a forward-only stream within the
   `--since` window so that arbitrarily large logs never have to be held in memory.
2. **Normalize each task into a signature.** Each record is reduced to the tuple
   `(task_type, tool_sequence, param_hash)`, where `tool_sequence` is the ordered list
   of tool names invoked and `param_hash` is a stable digest of the recurring
   parameter values and prompt templates observed in the record.
3. **Group and count.** Signatures are accumulated in a hash map keyed by the tuple,
   tracking occurrence count, latency and token totals, success count, and a bounded
   sample of task ids.
4. **Emit.** Any signature occurring `>= --min-occurrences` times is emitted as a
   `playbook` entry.

Each emitted entry contains:

- `signature` — the `(task_type, tool_sequence, param_hash)` tuple;
- `canonical_params` — the modal parameter values and prompt template for that
  signature;
- `avg_latency` — mean latency across matching records;
- `avg_tokens` — mean token cost across matching records;
- `success_count` — number of matching records that completed successfully;
- `example_task_ids` — up to 5 representative task ids from the group.

Playbooks are written to `knowledge/playbooks/*.json`, one file per entry, named from
the `task_type` and a short signature hash.

## Summary output and audit file

Each run prints a summary table of playbooks emitted per signature, with columns for
occurrence count, success count, average latency, average tokens, and dropped
`low-support` signatures. An audit file is written at `logs/kb_seed_audit.json`
recording the source, window, per-signature counts, emitted playbook paths, and
whether the run was a dry run.

## Backfill

`kb seed --backfill` re-runs the task-log ingestion idempotently. It reads the
existing `knowledge/playbooks/` index, skips any signature that already has a
playbook, and updates the canonical parameters, average latency, average tokens, and
success count of existing playbooks in place so a growing log never produces
duplicate entries for the same signature.