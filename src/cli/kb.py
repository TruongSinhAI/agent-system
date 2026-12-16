#!/usr/bin/env python3
"""kb -- knowledge-base CLI.

New top-level command group `kb`, registered on the root parser in
`src/cli/main.py` alongside the existing top-level commands so it
appears in `--help`. It owns the task-record corpus in
`knowledge/base.jsonl` (one JSON object per line, each carrying `id`,
`signature`, `note`, `tags`, `hit_count`, `confidence`, `domain`,
`last_used`, `status`, and `created_at`) and exposes the subcommands
below. The `kb stats` subcommand is additionally invoked by the daily
summary job so the corpus's hit rate lands in the morning digest.

    python -m src.cli kb stats
        Prints the entry count, the growth rate over the last 7 and 30
        days, the hit rate (entries with `hit_count` > 0 over the
        total), and the average tokens injected per task.

    python -m src.cli kb search <query> [--limit N]
        Returns the matching entries ranked best first, each with its
        score, and caps the printed results at `--limit N`.

    python -m src.cli kb promote <task_id>
        Manually marks the task record `<task_id>` as a canonical
        precedent that is never evicted from the store.

    python -m src.cli kb export --format json|md
        Dumps the whole corpus as JSON or as Markdown for backup or
        review.

`kb stats` is wired into the existing daily job, which appends its
output to `logs/daily_digest.md` so the hit rate is visible every
morning.
"""