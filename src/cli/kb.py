#!/usr/bin/env python3
"""kb -- knowledge-base CLI.

New top-level command group `kb`, registered on the root parser in
`src/cli/main.py` alongside the existing top-level commands so it
appears in `--help`. It owns the task-record corpus in
`knowledge/base.jsonl` (one JSON object per line, each carrying `id`,
`signature`, `note`, `tags`, `hit_count`, `confidence`, `domain`,
`last_hit`, `status`, and `created_at`) and exposes the subcommands
below. The `kb search` subcommand is additionally called by the task
executor as a pre-flight step, and `kb stats` is invoked by the daily
summary job so the corpus's hit rate lands in the morning digest.

    python -m src.cli kb add --tag X --text '...'
        Appends a new manually authored record built from `--text`,
        labelled with `--tag X`, to the corpus.

    python -m src.cli kb search <query>
        Ranks entries with a BM25 + substring hybrid over `signature`
        and `note`, and returns the top 5 hits with their scores.

    python -m src.cli kb promote <id>
        Marks the entry `<id>` as a durable rule and copies it into
        `rules/` so it is loaded verbatim on every run.

    python -m src.cli kb prune --older-than 90d --below-confidence 0.5
        Archives stale rows outside the `--older-than 90d` window and
        low-value rows below `--below-confidence 0.5` to
        `knowledge/archive.jsonl`.

    python -m src.cli kb stats
        Prints the entry count, the tag histogram, the top 10
        most-reused signatures, and growth over the last 7/30 days.

`kb search` is wired into the task executor: its top-5 results are
injected into the prompt as a pre-flight `## Relevant prior
knowledge` context block, and each retrieved entry has its
`hit_count` incremented and `last_hit` stamped. `kb stats` is wired
into the existing daily job, which appends its output to
`logs/daily_digest.md` so the hit rate is visible every morning.
"""