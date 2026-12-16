#!/usr/bin/env python3
"""kb -- knowledge-base CLI.

New top-level command group `kb`, registered on the root parser in
`src/cli/main.py` alongside the existing top-level commands so it
appears in `--help`. It owns the recipe store in `knowledge/base.jsonl`
(one JSON object per line, each carrying `id`, `signature`, `note`,
`tags`, `hit_count`, `confidence`, `domain`, `last_used`, `status`, and
`created_at`) and exposes the subcommands below. The `kb report` and
`kb digest` subcommands are additionally invoked by the daily summary
job so the store's health and its most-reused signatures land in the
morning digest.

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

    python -m src.cli kb promote <signature> --name <name>
        Writes a curated entry for `<signature>` to `kb/curated.md`
        under the given `--name`, flagged for manual review so a human
        confirms the wording before it is treated as canonical.

    python -m src.cli kb digest [--since 7d] [--top 20]
        Prints the most-reused signatures in the window, each with its
        reuse count, median duration, and a copy-pasteable prompt
        fragment. `--since 7d` bounds the window and `--top 20` caps
        the printed list.

    python -m src.cli kb prune --stale 30d
        Removes entries unused for 30 days (any duration suffix: `d`,
        `h`, `m`) from the store.

    python -m src.cli kb export --format jsonl
        Dumps the whole store as JSON Lines for backup.

`kb search` is also wired into the task planner: before execution, the
single top matching entry is injected into the system prompt so the plan
starts from the best-known strategy for that task description. `kb
digest` is wired into the existing daily job, which appends its output
to `logs/daily_digest.md`.
"""