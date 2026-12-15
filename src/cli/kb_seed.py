# `kb seed` — Bootstrap a Knowledge Base from Existing Artifacts

## Summary

Adds a new CLI command that populates an empty knowledge base from artifacts already
present in the repository or supplied as a URL, so operators do not have to author
entries by hand at onboarding time.

```
kb seed --from <path|url|dir> --mode {docs|logs|tasks} [--dry-run] [--max-entries 500]
```

`--dry-run` writes a reviewable JSONL file and commits nothing. Entries are only
written to `knowledge/entries/` when the operator re-runs without `--dry-run` after
reviewing that file.

## Options

| Flag | Default | Description |
| --- | --- | --- |
| `--from <path\|url\|dir>` | *(required)* | Source to ingest: a local path, a directory, or a fetchable URL. Relative paths are resolved against the repo root. The literal value `logs` selects the historical run-log store. |
| `--mode <mode>` | *(required)* | One of `docs`, `logs`, `tasks`. Selects the extractor and the entry categories permitted. |
| `--dry-run` | off | Extract, chunk, dedupe, and emit a JSONL preview file. Writes nothing to `knowledge/entries/`. |
| `--max-entries <n>` | `500` | Hard cap on entries emitted per run. Candidates beyond the cap are skipped and counted. |
| `--days <n>` | `30` | With `--from logs`, how far back to reach into historical run logs. |
| `--similarity-threshold <f>` | `0.92` | Near-duplicate cutoff used by the dedupe stage. |
| `--preview <path>` | `kb-seed-preview.jsonl` | Where the `--dry-run` JSONL preview is written. |
| `--force` | off | Permit seeding against a non-empty `knowledge/entries/`. |

## Behavior

1. **Walk the source.** Resolve `--from` and enumerate candidates according to
   `--mode`:
   - `docs` — everything under `docs/`, plus `README*` files at any directory level
   - `logs` — historical run logs under `.kb/runs/`, bounded by `--days`
   - `tasks` — task files and tracker exports referenced by the source path

   Binary files and paths matching the repo's ignore rules are skipped. URLs are
   fetched once and cached under `.kb/cache/` so re-runs are reproducible.

2. **Chunk.** Each artifact is split into passages of **200–800 tokens**. Boundaries
   prefer paragraph, then line, then hard truncation. Every passage receives a stable
   `chunk_id` of the form `<source_path>#<n>`, and offsets are tracked in absolute
   line numbers so provenance stays accurate.

3. **Dedupe.** Passages are deduplicated before extraction using a two-stage
   similarity check:
   - a cheap MinHash pass over shingles to reject obvious duplicates
   - an embedding-similarity pass on surviving pairs

   Two passages with similarity **≥ 0.92** are treated as duplicates. The first one
   seen (lowest `source_path`, then lowest chunk index) is kept; the rest are dropped
   and counted as `deduped` in the summary.

4. **Extract.** Each surviving passage is passed to the LLM extractor with a prompt
   restricted by mode:
   - `docs` — declarative facts, conventions, and past-decision rationales
   - `logs` — recurring command/tool sequences and the invariants they encode
   - `tasks` — task decomposition patterns and acceptance criteria

   Anything not falling into the permitted categories is discarded rather than stored.

5. **Emit entries.** Surviving candidates become entries carrying provenance
   metadata:

   ```json
   {
     "source_path": "docs/architecture.md",
     "chunk_id": "docs/architecture.md#7",
     "ingested_at": "2024-05-17T09:31:04Z",
     "confidence": 0.82
   }
   ```

   Emission stops at `--max-entries`; anything beyond the cap is skipped and reported.

6. **Summary table.** Always printed, to stdout:

   ```
   kb seed --from . --mode docs

   source          . (47 files)
   mode            docs
   chunks          318 passages (200-800 tokens)

   | outcome | count |
   | ---     | ---   |
   | added   | 85    |
   | skipped | 11    |
   | deduped | 22    |

   added 85 entries, capped at 500.
   ```

## Logs backfill

`kb seed --from logs --days 30` reaches into the historical run-log store and
extracts **recurring command/tool sequences** as procedural entries. A sequence is
considered recurring when it appears in at least three runs within the window; the
entry records the normalized sequence, the run count, and the provenance of the
first and last occurrence.

```
kb seed --from logs --days 30 --mode logs

source          .kb/runs (1,203 runs over 30 days)
mode            logs

| outcome | count |
| ---     | ---   |
| added   | 19    |
| skipped | 4     |
| deduped | 7     |

19 procedural entries from 41 recurring sequences.
```

## Dry-run review file

With `--dry-run`, every candidate entry is appended to the preview JSONL file — one
JSON object per line, in emission order — so the operator can review, edit, or
selectively discard before committing:

```jsonl
{"source_path":"docs/architecture.md","chunk_id":"docs/architecture.md#7","ingested_at":"2024-05-17T09:31:04Z","confidence":0.82,"category":"fact","body":"..."}
{"source_path":"docs/conventions.md","chunk_id":"docs/conventions.md#2","ingested_at":"2024-05-17T09:31:04Z","confidence":0.71,"category":"convention","body":"..."}
```

The dry-run run writes nothing else. Committing is an explicit second invocation
without `--dry-run`, which reads the reviewed preview file rather than re-extracting,
so what the operator approved is exactly what lands on disk.

## Safety

- The command refuses to run against a non-empty `knowledge/entries/` unless
  `--force` is passed, so it cannot silently rewrite an established base.
- Extraction is read-only; nothing outside `knowledge/entries/` and `.kb/` is touched.
- `--max-entries` bounds both LLM cost and the size of any single run.
- Entry names are derived deterministically from the entry slug, so re-running is
  idempotent; existing entries with the same slug are reported as conflicts rather
  than overwritten.