#!/usr/bin/env python3
"""kb -- knowledge-base CLI.

A small, dependency-free knowledge base built on a JSONL store
(`knowledge/entries.jsonl`) plus a derived search index
(`knowledge/index.json`).

Command groups
--------------
kb init
    Create the index if absent. Builds `knowledge/index.json` (vocabulary,
    posting lists, and embedding vectors) from `knowledge/entries.jsonl`
    and is idempotent: an existing index is left untouched unless
    `--rebuild` is passed. Safe to call from startup hooks.

    kb init
    kb init --rebuild

kb search <query> [--top-k 5] [--intent X] [--min-score 0.0] [--json]
    Hybrid retrieval: lexical BM25 over the entry corpus blended with a
    vector similarity score over the stored embeddings, so short queries
    still match entries that phrase things differently. Returns the top-k
    entries, each with

      * `score`       -- the blended relevance score,
      * `provenance`  -- the source task/trace IDs the entry was distilled
                         from, plus the first-seen and last-seen timestamps,
      * `seen_count`  -- how many times the entry has been retrieved,
      * `intent`      -- the normalized task intent bucket.

    `--intent` restricts retrieval to a single intent; `--min-score` drops
    weak matches below the given threshold.

    kb search "how do I retry a flaky deploy" --top-k 5
    kb search "rotate credentials" --intent auth --top-k 3 --json

kb stats [--json]
    Print a formatted summary of the store:

      * total entries and entries added today / this week,
      * growth rate over the last 7 and 30 days,
      * the top intents by `seen_count` (the intents that dominate traffic),
      * a staleness histogram bucketing entries by days since last
        retrieval (0-7, 7-30, 30-90, 90+).

    kb stats
    kb stats --json

kb promote <entry_id> --to playbook|prompt|rule [--json]
    Convert a high-frequency episodic entry into a durable, human-editable
    artifact. Promotion copies the entry's steps and observations into a
    target file under `knowledge/artifacts/`:

      --to playbook   append a step-by-step playbook section
      --to prompt     append a reusable prompt fragment
      --to rule       append an always-on rule / guardrail

    The promoted artifact is plain text and can be edited by hand; the
    original entry is marked `promoted: true` with its new artifact path so
    retrieval can prefer the durable form. Promotion refuses entries whose
    `seen_count` is below `--min-seen` (default 5) unless `--force` is used.

    kb promote e_0182 --to playbook
    kb promote e_0044 --to rule --min-seen 10 --json

kb dedupe [--threshold 0.92] [--dry-run] [--apply] [--json]
    Merge near-duplicate entries whose vector similarity exceeds
    `--threshold` (default 0.92). The surviving entry keeps the higher
    `seen_count`, sums the usage counters, and unions the provenance of
    both inputs. `--dry-run` prints the proposed merge pairs and the score
    of each pair without touching the store; `--apply` commits them and
    rewrites the index.

    kb dedupe --threshold 0.92 --dry-run
    kb dedupe --threshold 0.92 --apply

kb export [--format jsonl] [--out PATH] [--intent X] [--json]
    Serialize the store for backup or hand-off to other agents. The default
    `--format jsonl` writes one entry object per line to
    `knowledge/entries.jsonl`-compatible output (or to `--out` when given);
    `--intent` narrows the export to a single intent bucket.

    kb export --format jsonl
    kb export --format jsonl --out /tmp/kb-backup.jsonl --intent deploy

Registration
------------
The `kb` group is registered in `src/cli/main.py` alongside the existing
command groups, and `kb init` is invoked lazily by the search path so the
first query against a fresh checkout builds the index instead of failing.
Every subcommand accepts `--json` for scripting; the default output is
human-readable.
"""