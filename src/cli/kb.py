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

kb system kb <subcommand>
    Administrative view over the same store, grouped under `system`:

    kb system kb list [--task-type STR]
                      [--sort by_occurrences|by_success_rate|by_recency]
        List entries, filtered by task type (category) and sorted by
        occurrences (retrieval hits), success rate, or recency.

    kb system kb search <query> [--top-k N]
        Retrieval-only view of the normal search path, trimmed for scripts.

    kb system kb show <entry_id>
        Dump one entry in full.

    kb system kb promote <entry_id>
        Mark an entry canonical / high-trust (pins confidence at the
        canonical floor and excludes it from pruning).

    kb system kb retire <entry_id>
        Soft-delete an entry: it stays in the store for audit but is
        excluded from retrieval and from `list` by default.

    kb system kb stats
        Entry count, growth rate over the last 7 and 30 days, orphaned
        entries never retrieved, and the average retrieval-to-outcome
        correlation.

    kb system kb seed [--dry-run]
        Insert the built-in starter corpus; `--dry-run` only reports what
        would be written.

Every `system kb` subcommand accepts `--json` so it can be consumed by
scripts instead of the pretty terminal rendering.
"""

from __future__ import annotations

import argparse
import json
import math
