```python
#!/usr/bin/env python3
"""kb — operator-facing knowledge-base CLI.

Provides the ``kb`` subcommand group:

  kb search <query> [--type task_type] [--top-k N]
                                        ranked semantic retrieval over the KB
                                        (tf-idf cosine + tag/title/recency boosts)
  kb stats                              entry count, growth rate, top task types,
                                        hit/miss ratio, stale entries
  kb promote <entry_id> [--as rule]     mark a high-reuse entry as a canonical
                                        template and retire its duplicates
  kb dedupe [--threshold 0.92] [--apply]
                                        merge near-duplicate entries whose cosine
                                        similarity exceeds the threshold
  kb export --format md [--out PATH]    render the KB as a human-readable playbook

Everything is backed by a single JSON index at ``data/knowledge/index.json``
(override with ``KB_INDEX_PATH``).  Every subcommand accepts ``--json`` so the
output can be consumed by scripts and CI jobs.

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

DEFAULT_SEARCH_TOP_K = 5
DEFAULT_STALE_DAYS = 90
DEFAULT_GROWTH_WINDOW_DAYS = 30
DEFAULT_TOP_N = 5

# Entries whose cosine similarity exceeds this are treated as duplicates.
DEFAULT_DEDU