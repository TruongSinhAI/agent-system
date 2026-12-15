```python
#!/usr/bin/env python3
"""
nightly_template_promoter.py — nightly batch agent.

Pipeline
--------
1. Load `knowledge/base.jsonl` (one JSON object per executed task).
2. Cluster records by `task_type`.
3. Within each cluster, group by normalized tool sequence.
4. Promote a sequence when it was used **more than 20 times** and had a
   **100% success rate**.
5. Render the promoted sequence as a parameterized playbook with
   `{{placeholders}}` for every variable argument, and write it to
   `knowledge/templates/<task_type>.md`.
6. Emit a diff-style, PR-shaped summary to `reports/template_proposals.md`
   listing each proposed template, its sample size, and its average duration
   against the ad-hoc baseline for that task type.

Background agents
-----------------
`pattern-miner` — a second nightly agent, run via cron, that shares the same
knowledge base but works at a finer grain than the template promoter:

* It reads the task log (`knowledge/base.jsonl`).
* It clusters tasks by the pair `(tool_sequence, input_schema_hash)`, where
  `input_schema_hash` is a stable digest of the argument *shape* (sorted key
  names plus value types), not of the argument values.
* A cluster qualifies when it occurs **>= 5 times** (`PATTERN_MIN_FREQUENCY`).
* For every qualifying cluster it writes a candidate playbook to
  `knowledge/candidates/<pattern_name>.md` carrying the fields
  `pattern_name`, `frequency`, `avg_duration`, and `suggested_auto_apply`
  (true when `frequency >= 20` **and** the outcome variance is zero, i.e.
  every record in the cluster has the same `success` value).
* `--promote` moves candidates whose frequency is at or above
  `PATTERN_PROMOTE_FREQUENCY` (20) into `knowledge/entries/` automatically,
  instead of leaving them for human review.

Expected record schema (missing keys degrade gracefully):

    {
      "ts": "2024-05-02T03:11:07Z",
      "task_type": "pdf_extract",
      "tools": ["read_file", "ocr", "json_write"],
      "success": true,
      "duration_ms": 4210,
      "args": {"path": "/in/a.pdf", "lang": "eng", "schema": "v2"}
    }

Usage
-----
    python nightly_template_promoter.py
    python nightly_template_promoter.py --base knowledge/base.jsonl \
        --templates knowledge/templates --report reports/template_proposals.md \
        --min-uses 20 --dry-run
    python nightly_template_promoter.py --mine --promote
"""

from __future__ import annotations

import argparse
import collections
import datetime as _dt
import difflib
import hashlib
import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

DEFAULT_BASE = "knowledge/base.jsonl"
DEFAULT_TEMPLATES_DIR = "knowledge/templates"
DEFAULT_REPORT = "reports/template_proposals.md"

#: pattern-miner output locations.
DEFAULT_CANDIDATES_DIR = "knowledge/candidates"
DEFAULT_ENTRIES_DIR = "knowledge/entries"

#: A sequence must be used STRICTLY more than this many times.
MIN_USES = 20
#: A sequence must have this success rate (inclusive) to be promoted.
MIN_SUCCESS_RATE = 1.0
#: Placeholders are only emitted for args that vary across >= 2 records.
PLACEHOLDER_MIN_VARIANTS = 2
#: Maximum number of distinct values kept in the "observed values" note.
MAX_OBSERVED_VALUES = 6
#: Template body guard rails.
MAX_TEMPLATE_BYTES = 64 * 1024

#: pattern-miner: a (sequence, schema) cluster must occur at least this often.
PATTERN_MIN_FREQUENCY = 5
#: pattern-miner: candidates at or above this frequency are auto-promoted.
PATTERN_PROMOTE_FREQUENCY = 20
#: pattern-miner: minimum frequency for `suggested_auto_apply`.
PATTERN_AUTO_APPLY_FREQUENCY = 20

PLACEHOLDER_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")
SAFE_ARG_RE = re.compile(r"[^A-Za-z0-9_]+")

# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #


@dataclass
class Record:
    ts: str
    task_type: str
    tools: Tuple[str, ...]
    success: bool
    duration_ms: Optional[int]
    args: Dict[str, Any] = field(default_factory=dict)
    line_no: int = -1


@dataclass
class Cluster:
    task_type: str
    records: List[Record] = field(default_factory=list)

    @property
    def size(self) -> int:
        return len(self.records)

    def avg_duration(self, records: Optional[Sequence[Record]] = None) -> Optional[float]:
        pool = self.records if records is None else records
        vals = [r.duration_ms for r in pool if r.duration_ms is not None]
        if not vals:
            return None
        return sum(vals) / len(vals)


@dataclass
class Candidate:
    task_type: str
    sequence: Tuple[str, ...]
    records: List[Record]
    sample_size: int
    success_rate: float
    avg_duration: Optional[float]
    baseline_avg: Optional[float]
    adhoc_avg: Optional[float]
    delta_pct: Optional[float]
    template_path: Path
    template_body: str = ""
    previous_body: Optional[str] = None
    placeholders: List[str] = field(default_factory=list)

    @property
    def promoted(self) -> bool:
        return bool(self.template_body)

    @property
    def is_new(self) -> bool:
        return self.previous_body is None


@dataclass
class PatternCluster:
    """One `(tool_sequence, input_schema_hash)` bucket produced by pattern-miner."""

    pattern_name: str
    task_type: str
    sequence: Tuple[str, ...]
    schema_hash: str
    records: List[Record] = field(default_factory=list)
    candidate_path: Optional[Path] = None
    promoted_path: Optional[Path] = None

    @property
    def frequency(self) -> int:
