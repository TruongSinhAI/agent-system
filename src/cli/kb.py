#!/usr/bin/env python3
"""kb -- knowledge-base CLI.

New top-level command group `kb`, registered on the root parser in
`src/cli/__main__.py` so it appears in `--help` alongside the other
top-level commands. It owns the knowledge store in `knowledge/base.jsonl`
(one JSON object per line, each carrying `id`, `intent`, `body`, `tags`,
`confidence`, `hit_count`, and `ingested_at`) and exposes exactly nine
subcommands:

    python -m src.cli kb add --intent TEXT --body TEXT --tags a,b
        Ingest one entry. `--intent TEXT` is the short statement of what
        the entry is for, `--body TEXT` is the rule body that gets injected
        into prompts, and `--tags a,b` takes the comma-separated tags to
        file it under. The entry is appended to `knowledge/base.jsonl`
        with a freshly minted id and `ingested_at` stamped to now.

    python -m src.cli kb search <query>
        Retrieve against `<query>` using BM25 over the concatenation of
        each entry's `task_signature` and `prompt_used` fields, returning
        the top 5 hits. Each hit is printed as its score followed by its
        entry id, its reuse `count`, and its `last_used` timestamp, highest
        score first.

    python -m src.cli kb promote <id>
        Mark the entry named by `<id>` as a template and write it out to
        `templates/<task_type>.md`, with the `{{placeholders}}` in its body
        substituted from the values supplied as input.

    python -m src.cli kb stats
        Print the store census: entry count, the top 10 task_types by
        count, and the reuse rate, computed as
        tasks_that_matched_a_template / total tasks.

    python -m src.cli kb list [--type X] [--min-confidence 0.5]
        Enumerate the store. `--type X` restricts the listing to entries
        whose type matches, and `--min-confidence 0.5` drops anything
        scoring below that confidence. With neither flag every entry is
        listed, one per line, newest first.

    python -m src.cli kb show <id>
        Print one entry in full: intent, body, tags, confidence,
        hit_count, and `ingested_at`.

    python -m src.cli kb merge <id1> <id2>
        Fold two entries into one. The bodies are concatenated, the tags
        are unioned, the confidence is combined, and `<id1>` is kept while
        `<id2>` is dropped from the store.

    python -m src.cli kb prune --below-confidence 0.3 --older-than 30d
        Drop entries that have gone stale. `--below-confidence 0.3` is the
        confidence floor and `--older-than 30d` is the age threshold
        measured from `ingested_at`; both filters apply, and an entry must
        fail both to be removed. Without `--dry-run` the removal is
        applied.

    python -m src.cli kb export --format markdown > KNOWLEDGE.md
        Serialize the whole store to a single document. `--format
        markdown` emits one section per entry with its intent as the
        heading and its body, tags, and confidence beneath, suitable for
        redirecting into `KNOWLEDGE.md`.

Run with no arguments at all, `kb` prints a one-line summary of the
store: total entries, average confidence, and the top 5 entries by
`hit_count`.

`kb search` is also wired into the task dispatcher: before execution, a
matching template is injected into the system prompt, and the template
that was injected is logged on the task record so retrieval is auditable
after the fact.