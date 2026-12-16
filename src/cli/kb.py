#!/usr/bin/env python3
"""kb -- knowledge-base CLI.

New top-level command group `kb`, registered on the root parser in
`src/cli/main.py` alongside the existing top-level commands so it
appears in `--help`. It owns the recipe store in `knowledge/base.jsonl`
(one JSON object per line, each carrying `id`, `signature`, `note`,
`tags`, `hit_count`, `confidence`, `domain`, `last_used`, `status`, and
`created_at`) and exposes exactly four subcommands. The `kb report`
subcommand is additionally invoked by the daily summary job so the
store's health lands in the morning digest.

    python -m src.cli kb harvest [--since 7d] [--dry-run]
        Batch-distills recent task logs into KB entries. `--since 7d`
        bounds the window (any duration suffix: `d`, `h`, `m`), and
        `--dry-run` prints the entries that would be filed without
        writing them to the store.

    python -m src.cli kb search <query> [--domain X] [--top 5]
        Prints the matching entries, best first, each with its score,
        `hit_count`, and `confidence`. `--domain X` restricts the scan
        to one domain and `--top 5` caps the printed results.

    python -m src.cli kb promote <id> <id>
        Merges two duplicate entries: the surviving entry sums the two
        `hit_count` values and averages their `confidence`, then the
        absorbed entry is dropped from the store.

    python -m src.cli kb report
        Prints the entry count, the top-10 most-hit entries, the
        orphaned/never-retrieved entries, and coverage by domain.

`kb search` is also wired into the task planner: before execution, the
single top matching entry is injected into the system prompt so the plan
starts from the best-known strategy for that task description.
"""