```python
#!/usr/bin/env python3
"""kb — a tiny knowledge-base CLI.

Storage: knowledge/base.jsonl (one JSON object per line).

Commands
--------
  kb add <text> [--task-type T] [--tag TAG] [--json]
  kb search <query> [--top-k 5] [--min-score 0.7] [--tag TAG]
                    [--filter tag=VALUE] [--json]
  kb stats [--json]
  kb promote <id> [--json]
  kb plan <description> [--task-type T] [--top-k 3] [--min-score 0.6] [--json]

The `plan` command is the task-planner entry point: before a task of a
recurring type is executed it issues a kb search on the task description and
injects the top-k matching records into the prompt as a
`RELEVANT_PRIOR_RUNS` block.

`kb search <query>` is also the retrieval primitive used by the task runner:
with `--kb-auto` the runner embeds the task description, looks up the three
closest records above the 0.72 threshold and injects them into the system
prompt under a `## Prior successful executions of similar tasks` block. When
nothing clears the threshold the runner exits with code 3 so that calling
scripts can branch on "no prior art".
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
import time
import uuid
from dataclasses import dataclass
from typing import Iterable, Iterator, Optional

import numpy as np

# --------------------------------------------------------------------------
# Paths
# --------------------------------------------------------------------------

KB_DIR = os.environ.get("KB_DIR", os.path.join(os.getcwd(), "knowledge"))
KB_PATH = os.path.join(KB_DIR, "base.jsonl")

# Canonical entries are boosted by this amount when ranking.
CANONICAL_BOOST = 0.1

# Encoder identity. Entries record the encoder they were written with so that
# queries are always embedded with the same encoder used at write time.
ENCODER_NAME = os.environ.get("KB_ENCODER", "hash-tf-idf-v1")
ENCODER_DIM = int(os.environ.get("KB_DIM", "256"))

# Task types that are considered "recurring" and therefore always get a
# prior-run lookup from the planner before execution.
RECURRING_TASK_TYPES = (
    "ingest",
    "summarize",
    "triage",
    "release",
    "backfill",
    "report",
)

# How many prior runs the planner injects into the prompt.
PLANNER_TOP_K = int(os.environ.get("KB_PLANNER_TOP_K", "3"))
PLANNER_MIN_SCORE = float(os.environ.get("KB_PLANNER_MIN_SCORE", "0.6"))

PRIOR_RUNS_HEADER = "RELEVANT_PRIOR_RUNS"

# Defaults for the task-runner auto-retrieval path.
AUTO_TOP_K = 3
AUTO_MIN_SCORE = 0.72
PRIOR_RUNS_BLOCK = "## Prior successful executions of similar tasks"

# Exit code used when a search/auto-retrieval pass finds no match, so that
# shell scripts can branch on it.
NO_MATCH_EXIT_CODE = 3


# --------------------------------------------------------------------------
# Encoder
# --------------------------------------------------------------------------

_TOKEN_RE = None


def _tokens(text: str) -> list[str]:
    global _TOKEN_RE
    if _TOKEN_RE is None:
        import re

        _TOKEN_RE = re.compile(r"[a-z0-9]+")
    return _TOKEN_RE.findall(text.lower())


def encode(text: str, dim: int = ENCODER_DIM) -> list[float]:
    """