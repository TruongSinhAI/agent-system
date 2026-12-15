```python
#!/usr/bin/env python3
"""kb — operator-facing knowledge-base CLI.

Provides the ``kb`` subcommand group:

  kb list [--tag X] [--sort seen_count|last_used|success_rate] [--limit N]
                                        enumerate entries (optionally filtered by
                                        tag) ordered by reuse, recency or hit rate
  kb search <query> [--type task_type] [--top-k N]
                                        ranked semantic retrieval over the KB
                                        (embedding similarity search backed by a
                                        SQLite FTS5 index, so results are ranked
                                        both semantically and lexically;
                                        tf-idf cosine + tag/title/recency boosts)
  kb show <entry_id>                    print the full entry plus every task_id
                                        that contributed to it
  kb promote <entry_id> [--as rule]     mark a high-reuse entry as a canonical
                                        template and retire its duplicates
  kb promote <entry_id> --to rules      elevate a high-confidence entry into the
                                        system prompt/rules as a hard constraint
  kb prune [--older-than 90d] [--max-seen 0]
                                        drop stale or never-reused entries
  kb dedupe [--threshold 0.92] [--apply]
                                        merge near-duplicate entries whose cosine
                                        similarity exceeds the threshold
  kb export --format md [--out PATH]    render the KB as a human-readable playbook

Entries live in a single JSON index at ``data/knowledge/index.json`` (override
with ``KB_INDEX_PATH``).  Alongside it a SQLite FTS5 index is maintained at
``data/knowledge/fts.db`` (override with ``KB_FTS_PATH``) so that ``kb search``
can combine dense embedding similarity with lexical BM25 matching, and ``kb
list``/``kb prune`` can filter without loading the whole index.  Every
subcommand accepts ``--json`` so the output can be consumed by scripts and CI
jobs.

The module is intentionally dependency-free (stdlib only) and exposes:

  * ``build_parser()``            -> standalone argparse parser
  * ``register_kb_command()``     -> attach the group to an existing argparse tree
  * ``main()``                    -> console entry point (``python -m kb_cli``)

An optional thin click wrapper is provided in ``build_click_group()`` for
codebases whose main entrypoint uses click instead of argparse.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sqlite3
import sys
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

DEFAULT_INDEX_PATH = os.environ.get(
    "KB_INDEX_PATH",
    str(Path.cwd() / "data" / "knowledge" / "index.json"),
)

# SQLite FTS5 index kept next to the JSON index; rebuilt lazily on mismatch.
DEFAULT_FTS_PATH = os.environ.get(
    "KB_FTS_PATH",
    str(Path.cwd() / "data" / "knowledge" / "fts.db"),
)

DEFAULT_SEARCH_TOP_K = 5
DEFAULT_STALE_DAYS = 90
DEFAULT_GROWTH_WINDOW_DAYS = 30
DEFAULT_TOP_N = 5

# ``kb list`` ordering keys and the default page size.
LIST_SORT_FIELDS = ("seen_count", "last_used", "success_rate")
DEFAULT_LIST_SORT = "seen_count"
DEFAULT_LIST_LIMIT = 20

# ``kb prune`` defaults: entries untouched for longer than this are dropped,
# and --max-seen 0 additionally drops entries that were never reused.
DEFAULT_PRUNE_OLDER_THAN_DAYS = 90
DEFAULT_PRUNE_MAX_SEEN = 0

# Entries whose cosine similarity exceeds this are treated as duplicates.
DEFAULT_DEDU
```