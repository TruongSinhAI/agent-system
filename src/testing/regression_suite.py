```python
#!/usr/bin/env python3
"""regression run --from-trace / regen --from-traces / generate / report / prune

Samples completed tasks from the trace store, replays their inputs against the
current prompt/config in a sandbox, diffs the outputs against the stored
baseline, and fails the run on semantic drift beyond a threshold.

`regen --from-traces` compiles the top N KB entries (ordered by hit_count,
filtered by --min-hit-count) into executable replay tests. Each generated test
replays the stored tool_sequence and params against the current system and
asserts:

  (a) the same tool sequence is chosen,
  (b) duration and tool-call count stay within 1.5x the recorded baseline,
  (c) no retries occurred.

Tests are emitted as tests/regression/test_kb_<id>.py, run in CI nightly, and
on failure an issue is opened linking the KB entry id and the drifted metric.

`generate` builds the auto-generated regression suite: it samples the 20 most
recent successful tasks, stratified by task_type so no single task type can
dominate the suite, and freezes their inputs plus expected output-shape
assertions into tests/regression/cases/*.json. Run it on every prompt/rule/model
change via `regression run --baseline`, which executes the frozen cases and
refreshes the baseline report.

`report` prints the pass-rate delta versus the stored baseline and applies the
deploy gate: a regression larger than 5% (absolute pass-rate points) blocks the
deploy with exit code 2.

`prune --stale 30d` drops cases whose task_type has not run in 30 days.

Usage:
    regression run --from-trace [--days N] [--per-day N] [--threshold F]
                                 [--sandbox DIR] [--out DIR] [--model M]
                                 [--dry-run] [--verbose]

    regression run --baseline [--cases DIR] [--out DIR] [--model M]
                                   [--gate F] [--dry-run] [--verbose]

    regression regen --from-traces [--min-hit-count N] [--top N]
                                     [--out DIR] [--run] [--issue-repo R]

    regression generate [--cases DIR] [--count N] [--seed N] [--dry-run]

    regression report [--baseline FILE] [--cases DIR] [--gate F] [--json]

    regression prune --stale 30d [--cases DIR] [--dry-run]

Results are written to reports/regression/YYYY-MM-DD.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field, asdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

DEFAULT_PER_DAY = 20
DEFAULT_DAYS = 1
DEFAULT_THRESHOLD = 0.15
DEFAULT_SEED = 20240101
TRACE_STORE = Path(os.environ.get("TRACE_STORE", ".traces"))
REPORTS_DIR = Path(os.environ.get("REGRESSION_REPORTS", "reports/regression"))
BASELINE_DIR = Path(os.environ.get("REGRESSION_BASELINES", ".baselines"))
SANDBOX_ENTRY = "sandbox_replay.py"
KB_STORE = Path(os.environ.get("KB_STORE", ".kb"))
REGEN_TEST_DIR = Path(os.environ.get("REGEN_TEST_DIR", "tests/regression"))
REPLAY_TOLERANCE = 1.5

DEFAULT_GENERATE_COUNT = 20
CASES_DIR = Path(os.environ.get("REGRESSION_CASES", "tests/regression/cases"))
BASELINE_REPORT = Path(os.environ.get("REGRESSION_BASELINE_REPORT", "reports/regression/baseline.json"))
REGRESSION_GATE = 0.05
DEFAULT_STALE = "30d"
CASE_SCHEMA_VERSION = 1


# --------------------------------------------------------------------------- #
# semantic diff
# --------------------------------------------------------------------------- #
def _tokenize(text: str) -> list[str]:
    return [t for t in text.lower().replace("\r", "").split() if t]


def _ngrams(tokens: Sequence[str], n: int = 3) -> set[tuple[str, ...]]:
    if len(tokens) < n:
        return {tuple(tokens)} if tokens else set()
    return {tuple(tokens[i : i + n]) for i in range(len(tokens) - n + 1)}


def _jaccard(a: set[Any], b: set[Any]) -> float:
    if not a and not b:
        return 0.0
    union = a | b
    if not union:
        return 0.0
    return len(a & b) / len(union)


def semantic_distance(baseline: str, candidate: str) -> float:
    """Return a 0..1 drift score. 0 == identical, 1 == completely different."""
    if baseline == candidate:
        return 0.0
    b_tokens, c_tokens = _tokenize(baseline), _tokenize(candidate