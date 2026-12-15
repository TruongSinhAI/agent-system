#!/usr/bin/env python3
"""kb -- knowledge-base CLI (search / add / promote / stats / prune / export /
distill / query).

The `kb` group exposes the subcommands used both by operators and by the
agent runtime, all over the entry tree in `kb/entries/`, one JSON file per
entry, plus the compact retrieval index in `kb/base.jsonl`:

    python -m src.cli kb search <query> [--kind run_pattern|rule|fact]
                             [--top-k 5] [--json]
        Rank the store against `<query>` and return the top-k entries,
        highest score first, each line carrying its `hit_count` and
        `signature`. `--kind` restricts the ranking to one entry kind.
        Ranking is hybrid: a BM25 pass over the indexed fields (body,
        tags, signature, tools) blended with a cosine pass over entry
        embeddings when an embedder is available. This is the read path
        the task planner calls before every run.

    python -m src.cli kb add <text> --signature <sig> [--kind run_pattern]
                             [--tools a,b] [--tags a,b] [--source <task_id>]
        Append one entry to the store. `<text>` is the rule body,
        `--signature <sig>` pins the prompt signature the entry was
        distilled from, `--kind` picks run_pattern|rule|fact, `--tools`
        and `--tags` take comma-separated lists, and `--source <task_id>`
        records the task the entry came from so provenance survives
        promotion. Entries added this way start as `candidate` with a
        zero hit count.

    python -m src.cli kb promote <entry_id> --kind rule [--signature <sig>]
        Promote a high-hit run pattern into a durable rule: the entry's
        kind is rewritten to `--kind`, its status moves from `candidate`
        to `promoted`, and the promotion is stamped with the current UTC
        time. Refuses to touch ids that are not on disk.

    python -m src.cli kb stats
        Print the total entry count, the per-kind breakdown, the top-10
        entries by hit_count, and the stale entries (untouched for more
        than 30 days).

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

Wiring: `kb query` is called from the task planner, which injects the
top-3 matching prior trajectories into the system prompt as `precedent`
context before the model is called, and logs the injected pattern ids on
the resulting episode record so retrieval precision can be measured over
time. The group is registered by `register_kb()` from the main argparse
entrypoint in `src/cli/__main__.py`, alongside the existing `run`, `plan`,
and `doctor` commands.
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
PRECEDENT_TOP_K = 3
STALE_AFTER_DAYS = 30
STATS_TOP_N = 10
DISTILL_SINCE_DEFAULT = "7d"
DISTILL_MIN_CLUSTER_DEFAULT = 5
PRUNE_MIN_CONFIDENCE_DEFAULT = 0.3
BM25_K1 = 1.5
BM25_B = 0.75
EMBEDDING_WEIGHT = 0.35
KINDS =