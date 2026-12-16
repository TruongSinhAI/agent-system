#!/usr/bin/env python3
"""kb -- knowledge-base CLI.

New top-level command group `kb`, registered on the root parser in
`src/cli/__main__.py` so it appears in `--help` alongside the other
top-level commands. It owns the recipe store in `knowledge/base.jsonl`
(one JSON object per line, each carrying `id`, `task_description`,
`strategy`, `tags`, `occurrences`, `score`, `last_used`, `status`, and
`created_at`) and exposes exactly four subcommands. Every subcommand
also accepts `--json` so it can be driven from scripts and pipelines:

    python -m src.cli kb list [--tag X] [--min-occurrences N] [--json]
        Tabular dump of entries ranked by occurrences, highest first.
        `--tag X` restricts the dump to entries carrying that tag and
        `--min-occurrences N` drops entries seen fewer than `N` times.
        With no flags every entry is listed; `--json` emits the same
        rows as a JSON array instead of the table.

    python -m src.cli kb query "<task description>" --top-k 5 [--json]
        Embeds `<task description>`, retrieves the `--top-k 5` most
        relevant entries, and prints each one with its winning strategy
        and stats (occurrences, score, last use). `--json` emits the
        ranked hits as a JSON array for scripting.

    python -m src.cli kb promote <id> --tag X [--json]
        Mark the entry named by `<id>` as canonical and file it under
        `--tag X`, making it eligible for injection into prompts and
        exempt from the eviction sweep. `--json` prints the updated
        entry as JSON.

    python -m src.cli kb export --format md > KNOWLEDGE.md [--json]
        Render the store as `--format md` markdown for redirection into
        `KNOWLEDGE.md`; `--json` renders the store as JSON instead.

`kb query` is also wired into the task planner: before execution, the
single top matching entry is injected into the system prompt so the plan
starts from the best-known strategy for that task description.
"""