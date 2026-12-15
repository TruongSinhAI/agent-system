```python
#!/usr/bin/env python3
"""kb — operator-facing knowledge-base CLI.

Provides the ``kb`` subcommand group with four actions:

  kb stats                              entry count, growth rate, top-retrieved
                                        patterns and entries stale for >90d
  kb search <query>                     top-5 ranked entries with scores
  kb lint                               duplicate / contradictory / empty entries
  kb promote <episode_id> --to patterns promote a captured episode into a durable
                                        rule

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

INDEX_VERSION = 1

KIND_EPISODE = "episode"
KIND_PATTERN = "pattern"
KIND_RULE = "rule"
DURABLE_KINDS = (KIND_PATTERN, KIND_RULE)

# Where `kb promote <id> --to <target>` is allowed to send an episode.
PROMOTE_TARGETS = {
    "patterns": KIND_PATTERN,
    "pattern": KIND_PATTERN,