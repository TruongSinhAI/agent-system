"""kb-cli mine — mine the knowledge base for optimization opportunities.

Usage
-----
    kb-cli mine [--task-type TYPE] [--top N] [--json] [--apply]
    kb-cli mine --apply-id <suggestion-id> [--apply-id ...]

The command runs three heuristics over the playbook corpus:

(a) **Macro hoisting** — steps that appear in more than ``HOIST_THRESHOLD``
    (default 80%) of the playbooks for a given task type are proposed as a
    reusable macro.

(b) **Result caching** — sub-sequences in which the same tool is called with
    near-identical arguments (``CACHE_SIMILARITY`` >= 0.95 after normalising
    volatile fields) are proposed as cached calls with a TTL.

(c) **Parallelization** — task types whose p95 latency exceeds
    ``LATENCY_RATIO`` x p50 latency (default 3x) are scanned for mutually
    independent steps that can be executed concurrently.

Ranked suggestions are written to ``reports/optimization_candidates.md``.
With ``--apply`` (or an explicit ``--apply-id``) the approved suggestions are
appended to ``config/rules/patterns.yaml``.
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# Thresholds / defaults
# --------------------------------------------------------------------------

DEFAULT_KB_DIR = Path("kb")
DEFAULT_RULES_PATH = Path("config/rules/patterns.yaml")
DEFAULT_REPORT_PATH = Path("reports/optimization_candidates.md")

HOIST_THRESHOLD = 0.80
CACHE_SIMILARITY = 0.95
LATENCY_RATIO = 3.0

DEFAULT_CACHE_TTL_SECONDS = 300
TOKEN_SAVINGS_WEIGHT = 0.02  # tokens -> "ms-equivalent" when ranking

# Arguments whose values change on every invocation and must not defeat
# near-identity detection.
VOLATILE_ARG_KEYS = {
    "timestamp", "ts", "now", "request_id", "requestid", "trace_id",
    "traceid", "correlation_id", "nonce", "uuid", "session", "session_id",
    "attempt", "run_id", "job_id",
}

_VOLATILE_VALUE_RE = re.compile(
    r"\b(?:\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?"
    r"|\d{10,13}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\b",
    re.IGNORECASE,
)


# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------


@dataclass
class Step:
    """A single normalized step inside a playbook."""

    index: int
    tool: str
    args: Dict[str, Any]
    latency_ms: float = 0.0
    tokens: int = 0
    depends_on: Tuple[int, ...] = ()
    name: str = ""

    @property
    def signature(self) -> str:
        """Structural signature used for hoist detection."""
        keys = ",".join(sorted(normalize_args(self.args).keys()))
        return f"{self.tool}({keys})"

    @property
    def label(self) -> str:
        return self.name or self.signature


@dataclass
class Playbook:
    path: Path
    task_type: str
    name: str
    steps: List[Step]
    total_latency_ms: float = 0.0
    total_tokens: int = 0
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass
class Suggestion:
    """A single ranked optimization candidate."""

    kind: str                 # 'macro' | 'cache' | 'parallelize'
    task_type: str
    title: str
    rationale: str
    time_saved_ms: float
    tokens_saved: int
    confidence: float
    evidence: List[str] = field(default_factory=list)
    pattern: Dict[str, Any] = field(default_factory=dict)
    suggestion_id: str = ""

    @property
    def score(self) -> float:
       