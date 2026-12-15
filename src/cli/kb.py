```python
#!/usr/bin/env python3
"""kb -- knowledge-base CLI.

A small, dependency-free knowledge base built on a JSONL store
(`knowledge/entries.jsonl`).

Command groups
--------------
kb search <query> [--k 5] [--category X]
    BM25 retrieval over the entry corpus, optionally blended with a
    lightweight embedding similarity score (hybrid retrieval).

kb add <category> --text "..."
    Append a new entry.

kb promote <entry_id> --confidence 0.9
    Bump the confidence of an existing entry.

kb prune --below-confidence 0.3 --older-than 30d
    Remove weak and/or stale entries.

kb stats
    Print a formatted table: entry count, hit rate, top categories.

kb search "<query>" [--top-k 5] [--domain <d>]
    Hybrid retrieval (semantic embedding similarity blended with keyword
    BM25) over the entry corpus, optionally restricted to one domain.
    Renders the matched signature, its procedure steps, and hit_count.

kb ingest --file <path> --domain <d>
    Manually inject entries from a markdown or JSON file. Markdown files
    are split on headings (each `##`/`###` heading becomes an entry whose
    body lines become its procedure steps); JSON files may contain a list
    of entry objects or an `{"entries": [...]}` mapping.

kb promote <entry_id> --score <float>
    Mark a retrieved entry as validated. A validated entry gets its
    retrieval score clamped to at least the given value, which boosts its
    rank on subsequent searches.

kb stats
    Report the entry count, the top-10 most-hit signatures, and stale
    entries that have not been retrieved for 30 days.

kb system kb <subcommand>
    Administrative view over the same store, grouped under `system`:

    kb system kb list [--task-type STR]
                      [--sort by_occurrences|by_success_rate|by_recency]
        List entries, filtered by task type (category) and sorted by
        occurrences (retrieval hits), success rate, or recency.

    kb system kb search <query> [--top-k N]
        Retrieval-only view of the normal

kb <subcommand>
    Knowledge-base command group, registered in the main CLI entrypoint
    alongside the existing commands. Every subcommand accepts `--json`
    so it can be scripted; the default output is human-readable.

    kb stats [--json]
        Entry count, growth per day, coverage broken down by task_type,
        the top-N most-reused patterns, and a staleness report.

    kb search "<query>" [--limit 10] [--json]
        Semantic search over the KB. Prints a relevance score per hit and
        the full trajectory (steps, observations, and outcome) for each
        match.

    kb ingest --file <path> [--tags a,b] [--json]
        Manual curation of external documents or notes into the KB.
        Markdown files are split on headings; JSON files may hold a list
        of entries or an `{"entries": [...]}` mapping. Tags are applied
        to every entry created from the file.

    kb prune [--below-success 0.5] [--older-than 30d]
             [--dry-run] [--apply] [--json]
        Retire low-performing or stale entries. `--dry-run` previews what
        would be retired; `--apply` commits the retirement to the store.
```