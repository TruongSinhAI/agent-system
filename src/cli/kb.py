#!/usr/bin/env python3
"""kb -- knowledge-base CLI.

New top-level command group `kb`, registered on the root parser in
`src/cli/main.py` alongside the existing top-level commands so it
appears in `--help`. It owns the recipe store in `knowledge/base.jsonl`
(one JSON object per line, each carrying `id`, `signature`, `note`,
`tags`, `occurrences`, `weight`, `domain`, `last_used`, `status`, and
`created_at`) and exposes exactly four subcommands. Every subcommand
also accepts `--json` so it can be driven from scripts and pipelines:

    python -m src.cli kb search "<query>" [--top-k 5] [--embed] [--json]
        Hybrid retrieval over the store: BM25 scoring over signatures
        and notes, optionally blended with an embedding similarity when
        `--embed` is passed. Returns the `--top-k 5` best hits, each
        with its score and the winning strategy. `--json` emits the
        ranked hits as a JSON array for scripting.

    python -m src.cli kb add --signature <s> --note <text> --tags <csv> [--json]
        Files a manual entry: `--signature <s>` is the canonical
        signature, `--note <text>` the free-form strategy note, and
        `--tags <csv>` the comma-separated tag list. `--json` prints the
        stored entry as JSON.

    python -m src.cli kb promote <entry_id> [--json]
        Mark the entry named by `<entry_id>` as a verified playbook and
        bump its weight, making it eligible for injection into prompts
        and exempt from the eviction sweep. `--json` prints the updated
        entry as JSON.

    python -m src.cli kb stats [--json]
        Prints the entry count, the top-10 most frequent signatures, the
        average duration per domain, and the stale entries not seen in
        30 days. `--json` renders the same report as a JSON object.

`kb search` is also wired into the task planner: before execution, the
single top matching entry is injected into the system prompt so the plan
starts from the best-known strategy for that task description.
"""