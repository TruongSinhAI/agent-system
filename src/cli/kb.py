#!/usr/bin/env python3
"""kb -- knowledge-base CLI.

New top-level command group `kb`, registered on the root parser in
`src/cli/__main__.py` so it appears in `--help` alongside the other
top-level commands. It owns the recipe store in `knowledge/base.jsonl`
(one JSON object per line, each carrying `id`, `key`, `task_type`,
`args`, `value`, `seen_count`, `last_used`, `status`, and `created_at`)
and exposes exactly six subcommands:

    python -m src.cli kb list [--task-type X] [--min-seen N] [--sort seen_count|last_used]
        Browse the store. `--task-type X` restricts the listing to
        entries filed under that task type, `--min-seen N` drops entries
        seen fewer than `N` times, and `--sort seen_count|last_used`
        orders the rows by reuse count or by recency of last use. With no
        flags every entry is listed, newest first, one per line.

    python -m src.cli kb top --limit 20
        Print the most-reused recipes, highest `seen_count` first, capped
        at `--limit 20` rows.

    python -m src.cli kb search "<query>"
        Semantic retrieval against `<query>`, returning the top 5
        matching entries together with the winning `args` that produced
        each of them.

    python -m src.cli kb promote <id>
        Mark the entry named by `<id>` as canonical, making it eligible
        for injection into prompts and exempt from the eviction sweep.

    python -m src.cli kb prune --older-than 30d --seen-less-than 2
        Evict stale entries: those unused for `--older-than 30d` measured
        from `last_used` and seen fewer than `--seen-less-than 2` times.

    python -m src.cli kb stats
        Print the store census: total entry count, coverage broken down
        by `task_type`, and the reuse rate across the store.

`kb search` is also wired into the task planner: before execution, the
single top matching entry is injected into the system prompt so the plan
starts from the best-known recipe for that task type.
"""