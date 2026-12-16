#!/usr/bin/env python3
"""kb -- knowledge-base CLI (search / add / list / promote / retire / stats /
prune / export / distill / query / ingest / harvest / consolidate).

The `kb` group exposes the subcommands used both by operators and by the
agent runtime, all over the entry tree in `kb/entries/`, one JSON file per
entry, plus the compact retrieval index in `kb/base.jsonl`:

    python -m src.cli kb search <query> [--k N]
        Semantic + signature match over the entry store. `<query>` is
        ranked against the indexed fields and, when an embedder is
        available, against entry embeddings; entries whose `signature`
        matches the query's trace signature are boosted. `--k N` caps the
        result set (default `TOP_K_DEFAULT`) and returns the hits highest
        score first, each with its `hit_count` and `signature`. This is
        backed by the same embedding/index path the agent runtime uses at
        run time, so operators and the agent share one retrieval
        implementation and cannot drift apart.

    python -m src.cli kb add --text "..." --tags a,b
        Manual entry. `--text "..."` is the rule body and `--tags a,b`
        takes the comma-separated tags to file it under. Writes one entry
        under `kb/entries/` with status `candidate`, hit count zero, and a
        freshly minted id.

    python -m src.cli kb stats
        Entry count, the top-20 entries by hit_count, and the stale
        entries (hit_count == 0 and age > 30d). The same census is
        rendered into the daily report.

    python -m src.cli kb prune --stale-days 30 --dry-run
        Drop stale entries. `--stale-days 30` is the age threshold and
        `--dry-run` prints the entries that would be removed and writes
        nothing; without it the removal is applied.

    python -m src.cli kb search <query> [--kind run_pattern|rule|fact]
                             [--limit N] [--json]
        Rank the store against `<query>` and return the top-N entries,
        highest score first, each line carrying its `hit_count` and
        `signature`. `--limit` (alias `--top-k`) caps the result set and
        defaults to `TOP_K_DEFAULT`; `--kind` restricts the ranking to one
        entry kind. Ranking is hybrid: a BM25 pass over the indexed fields
        (body, tags, signature, tools) blended with a cosine pass over
        entry embeddings when an embedder is available. Each hit is
        returned with its blended confidence score so the caller can see
        how strong the precedent is. This is the read path the task
        planner calls before every run.

    python -m src.cli kb add <text> --signature <sig> [--kind run_pattern]
                             [--tools a,b] [--tags a,b] [--source <task_id>]
        Append one entry to the store. `<text>` is the rule body,
        `--signature <sig>` pins the prompt signature the entry was
        distilled from, `--kind` picks run_pattern|rule|fact, `--tools`
        and `--tags` take comma-separated lists, and `--source <task_id>`
        records the task the entry came from so provenance survives
        promotion. Entries added this way start as `candidate` with a
        zero hit count.

    python -m src.cli kb add --task-id <id> --tags a,b [--body '...']
        Promote a finished task result into curated knowledge by hand:
        `--task-id <id>` stamps the provenance of the task the result came
        from, `--tags a,b` takes the comma-separated tags to file it
        under, and `--body '...'` carries the rule text when it is not
        read from the task record. Writes one entry under `kb/entries/`
        with status `candidate`, hit count zero, and a freshly minted id.

    python -m src.cli kb add --type procedure --task-type <name> --body '...'
        Operator-shaped write path: `--type` is the entry kind

The `kb` group is registered on the root parser below, so it shows up in
`--help` alongside the other top-level commands:

    kb
      search <query> [-k N]
      promote <id> --confidence 0.9
      prune --below-seen 2 --older-than 30d
      stats

The four verbs are the operator-facing surface of the store:

    python -m src.cli kb search <query> [-k N]
        Print the top matching knowledge entries for `<query>`, one line
        per hit, each carrying its blended retrieval `score` and its
        `seen_count` (how many runs have pulled the entry). `-k N` caps
        the result set; the default is `TOP_K_DEFAULT`. Hits are ordered
        score-descending, so the first line is the precedent the planner
        would have used.

    python -m src.cli kb promote <id> --confidence 0.9
        Manually mark the entry `<id>` as a trusted playbook: the entry's
        status flips to `trusted`, its confidence is set to the supplied
        value (0.0-1.0), and the promotion is recorded in the entry's
        history with a timestamp. Trusted entries are exempt from the
        garbage collector below and are boosted in ranking, which is how
        a hand-curated rule outlives the automatic distillation pass.

    python -m src.cli kb prune --below-seen 2 --older-than 30d
        Garbage-collect low-signal entries. An entry is removed when its
        `seen_count` is strictly below `--below-seen` *and* it is older
        than `--older-than` (a duration such as `30d`, `12h`, or `2w`).
        Trusted entries are never collected. The run prints the entries it
        dropped and the count remaining; pass `--dry-run` to see the same
        list without writing anything.

    python -m src.cli kb stats
        Print three numbers: the total entry count in the store, the
        top-10 most reused playbooks by `seen_count` (id, kind, and count
        per line), and the average retrieval hit rate -- the fraction of
        planner lookups over the reporting window that returned at least
        one entry above the confidence floor.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.cli.root import register_subcommand  # root argparse/click wiring
from src.kb.store import KbStore, load_store
from src.kb.rank import rank_entries
from src.kb.duration import parse_duration

TOP_K_DEFAULT = 5
PRUNE_BELOW_SEEN_DEFAULT = 2
PRUNE_OLDER_THAN_DEFAULT = "30d"
PROMOTE_CONFIDENCE_DEFAULT = 0.9
STATS_TOP_N = 10


def _cmd_kb_search(args: argparse.Namespace) -> int:
    store = load_store()
    hits = rank_entries(store, args.query, k=args.k or TOP_K_DEFAULT)
    for hit in hits:
        print(
            f"{hit['id']}  score={hit['score']:.3f}  "
            f"seen_count={hit.get('seen_count', 0)}  {hit['body'][:80]}"
        )
    if not hits:
        print("no matches")
    return 0


def _cmd_kb_promote(args