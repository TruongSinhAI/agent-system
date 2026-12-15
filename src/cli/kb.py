#!/usr/bin/env python3
"""kb -- knowledge-base CLI (search / add / list / promote / retire / stats /
prune / export / distill / query).

The `kb` group exposes the subcommands used both by operators and by the
agent runtime, all over the entry tree in `kb/entries/`, one JSON file per
entry, plus the compact retrieval index in `kb/base.jsonl`:

    python -m src.cli kb search <query> [--kind run_pattern|rule|fact]
                             [--limit N] [--json]
        Rank the store against `<query>` and return the top-N entries,
        highest score first, each line carrying its `hit_count` and
        `signature`. `--limit` (alias `--top-k`) caps the result set and
        defaults to `TOP_K_DEFAULT`; `--kind` restricts the ranking to one
        entry kind. Ranking is hybrid: a BM25 pass over the indexed fields
        (body, tags, signature, tools) blended with a cosine pass over
        entry embeddings when an embedder is available. This is the read
        path the task planner calls before every run.

    python -m src.cli kb add <text> --signature <sig> [--kind run_pattern]
                             [--tools a,b] [--tags a,b] [--source <task_id>]
        Append one entry to the store. `<text>` is the rule body,
        `--signature <sig>` pins the prompt signature the entry was
        distilled from, `--kind` picks run_pattern|rule|fact, `--tools`
        and `--tags` take comma-separated lists, and `--source <task_id>`
        records the task the entry came from so provenance survives
        promotion. Entries added this way start as `candidate` with a
        zero hit count.

    python -m src.cli kb list [--sort occurrences|recent|id] [--kind <kind>]
                             [--limit N]
        List stored entries without querying. `--sort occurrences` orders
        by descending hit count (the default), `--sort recent` by
        descending `updated_at`, and `--sort id` lexicographically by
        entry id. `--limit` caps the listing.

    python -m src.cli kb promote <entry_id> --kind rule [--signature <sig>]
                             [--confidence 0.9]
        Promote a high-hit run pattern into a durable rule: the entry's
        kind is rewritten to `--kind`, its status moves from `candidate`
        to `promoted`, an optional `--confidence` prior is stamped onto
        the entry, and the promotion is stamped with the current UTC
        time. Refuses to touch ids that are not on disk.

    python -m src.cli kb retire <entry_id>
        Mark an entry `retired` so it drops out of retrieval and listing
        defaults while its record stays on disk for audit. Idempotent.

    python -m src.cli kb stats
        Print the total entry count, the per-kind breakdown, the top-10
        most-retrieved entries by hit_count, the store-wide hit rate
        (entries with hit_count > 0 over all live entries), and the stale
        entries (untouched for more than 30 days).

    python -m src.cli kb prune --older-than 90d [--dry-run]
    python -m src.cli kb prune --stale 30d [--min-confidence 0.3] [--dry-run]
        Drop entries older than the given age. `--dry-run` prints the
        entries that would be removed and writes nothing; without it the
        removal is applied. `--stale` is the alias used by the nightly
        job, and `--min-confidence` additionally drops entries whose
        retrieval confidence never rose above the threshold.

    python -m src.cli kb export --format json [--out <path>]
        Serialise the whole store. `--format json` (the only format today)
        writes a JSON array of entry objects, to `--out` or to stdout.

    python -m src.cli kb distill [--since 7d] [--min-cluster 5]
        Run the clustering/promotion job: bucket the entries created
        inside the `--since` window by (kind, signature, tool-set), keep
        the buckets that reached `--min-cluster` members, and print one
        candidate pattern per surviving bucket with its member count,
        mean hit count, and the signature it would be distilled from.
        Nothing is written; promotion stays a human/agent decision made
        through `kb promote`.

    python -m src.cli kb query <text> [--top-k 5]
        Hybrid retrieval over `kb/base.jsonl`: BM25 over the indexed
        fields blended with cosine similarity over stored embeddings,
        rescaled to a 0..1 confidence. Prints the matching patterns with
        their confidence, kind, and hit count.

Wiring: `kb search` is called from the agent's preflight, which injects the
top-3 matching entries into the system prompt as `precedent` context before
task execution, and logs the injected entry ids on the resulting episode
record so retrieval precision can be measured over time. The group is
registered by `register_kb()` from the main argparse entrypoint in
`src/cli/__main__.py`, alongside the existing `run`, `plan`, and `doctor`
commands.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable, List, Optional, Sequence

ENTRY_DIR = Path("kb/entries")
BASE_FILE = Path("kb/base.jsonl")
EPISODE_FILE = Path("kb/episodes.jsonl")
TOP_K_DEFAULT = 5