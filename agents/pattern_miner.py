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
"""

from __future__ import annotations

import argparse
import collections
import datetime as _dt
import difflib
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


# --------------------------------------------------------------------------- #
# Loading
# --------------------------------------------------------------------------- #


def _coerce_tools(raw: Any) -> Tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        parts = re.split(r"[>\u2192,\s]+", raw)
        return tuple(p.strip() for p in parts if p.strip())
    if isinstance(raw, (list, tuple)):
        return tuple(str(t).strip() for t in raw if str(t).strip())
    return (str(raw),)


def _coerce_success(raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return raw != 0
    if isinstance(raw, str):
        return raw.strip().lower() in {"1", "true", "yes", "y", "ok", "success"}
    return False


def _coerce_duration(raw: Any) -> Optional[int]:
    if raw is None:
        return None
    try:
        return int(round(float(raw)))
    except (TypeError, ValueError):
        return None


def load_records(path: Path) -> List[Record]:
    """Read the JSONL knowledge base, skipping blank/malformed lines."""
    records: List[Record] = []
    if not path.exists():
        return records
    with path.open("r", encoding="utf-8") as fh:
        for line_no, line in enumerate(fh, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                print(f"[warn] base.jsonl:{line_no}: malformed JSON — skipped", file=sys.stderr)
                continue
            if not isinstance(obj, dict):
                continue
            tools = _coerce_tools(
                obj.get("tools") or obj.get("tool_sequence") or obj.get("sequence")
            )
            if not tools:
                continue
            args = obj.get("args")
            if not isinstance(args, dict):
                args = {}
            records.append(
                Record(
                    ts=str(obj.get("ts", "")),
                    task_type=str(obj.get("task_type") or obj.get("type") or "unknown"),
                    tools=tools,
                    success=_coerce_success(
                        obj.get("success",