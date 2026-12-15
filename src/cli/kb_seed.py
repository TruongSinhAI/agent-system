# `kb seed` — Bootstrap a Knowledge Base from Existing Artifacts

## Summary

Adds a new CLI command that populates an empty knowledge base from artifacts already
present in the repository, so operators do not have to author entries by hand at
onboarding time.

```
kb seed --source <path> [--dry-run]
```

`--dry-run` is the default. Entries are only written to disk when the operator
explicitly passes `--no-dry-run`.

## Options

| Flag | Default | Description |
| --- | --- | --- |
| `--source <path>` | *(required)* | Root path to scan. Relative paths are resolved against the repo root. |
| `--dry-run` | **on** | Extract and summarize, print the diff summary, write nothing. |
| `--no-dry-run` | — | Commit the extracted entries to `knowledge/entries/`. |
| `--max-chunk-tokens <n>` | `4000` | Upper bound on chunk size sent to the summarizer. |
| `--min-confidence <f>` | `0.6` | Drop extracted entries below this confidence score. |
| `--include-history` | on | Also scan commit history (`git log`). Disable with `--no-include-history`. |

## Behavior

1. **Scan.** Walk `--source` and collect candidate artifacts:
   - everything under `docs/`
   - `README*` files at any directory level
   - commit history, via `git log --format=%H%x1f%an%x1f%ad%x1f%s%x1f%b`, when
     `--include-history` is set
   Other file types are ignored. Binary files and paths matching the repo's ignore
   rules are skipped.

2. **Chunk.** Each artifact is split into chunks of at most `--max-chunk-tokens`.
   Chunk boundaries prefer paragraph, then line, then hard truncation. Chunk offsets
   are tracked in absolute line numbers so provenance stays accurate.

3. **Extract.** Each chunk is passed to the LLM summarizer with a prompt restricted
   to three categories:
   - **declarative facts** — statements about how the system is or behaves
   - **conventions** — agreed-upon styles, patterns, and constraints
   - **past-decision rationales** — why a choice was made, recovered from commit
     messages and bodies

   Anything not falling into these categories is discarded rather than stored.

4. **Emit entries.** Surviving candidates become entries carrying provenance metadata:

   ```json
   {
     "source_file": "docs/architecture.md",
     "source_line_range": [142, 178],
     "extracted_at": "2024-05-17T09:31:04Z",
     "confidence": 0.82
   }
   ```

   For history-derived entries, `source_file` is the commit SHA and
   `source_line_range` is `null`.

   Entries below `--min-confidence` are dropped and counted in the summary.

5. **Write.** In non-dry-run mode, entries are written one file per entry into
   `knowledge/entries/`, using a deterministic name derived from the entry slug so
   re-running is idempotent. Existing entries with the same slug are not overwritten;
   they are reported as conflicts.

6. **Diff summary.** Always printed, to stdout:

   ```
   kb seed --source . [dry-run]

   scanned      47 files, 1,203 commits
   chunks       318
   extracted    96 candidates
   dropped      11 below min-confidence (0.60)

   would add    85 entries
   conflicts     0
   by category   facts 41 | conventions 29 | rationale 15

   dry-run: no files written. Re-run with --no-dry-run to commit.
   ```

## Safety

- The command refuses to run against a non-empty `knowledge/entries/` unless
  `--force` is passed, so it cannot silently rewrite an established base.
- Extraction is read-only; nothing outside `knowledge/entries/` is touched.
- Every write in commit mode is preceded by the diff summary the operator already
  reviewed in dry-run mode.