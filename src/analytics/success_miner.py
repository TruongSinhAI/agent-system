Success pattern miner — the mirror of failure analysis.

Scans ``raw_tasks.jsonl`` for high-frequency, low-variance task signatures and
promotes them into executable playbooks: a named, parameterized recipe
(ordered tool-call sequence + validated params) persisted to
``data/knowledge/playbooks.json``.

Wired into the planner so a matched signature short-circuits reasoning and
replays the recipe directly, falling back to full planning on any step error.

Because failures are currently 0, the same pass also mines *successes*:
``mine_successes()`` groups successful traces by ``task_type`` and emits
(a) the fastest-and-cheapest arg set per group as the default "golden recipe",
(b) p50/p95 duration and token statistics, and (c) a "near-miss" detector
flagging tasks that succeeded but exceeded p95 latency or 2x median tokens.
The result is rendered to ``reports/optimization_report.md`` and exposed via
``kb optimize``, scheduled nightly.

CLI:
    kb playbooks --min-frequency 10
    kb promote <signature_id>
    kb optimize --min-count 5
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import statistics
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

RAW_TASKS_PATH = os.environ.get("KB_RAW_TASKS", "data/raw_tasks.jsonl")
PLAYBOOKS_PATH = os.environ.get("KB_PLAYBOOKS", "data/knowledge/playbooks.json")
REPORTS_PATH = os.environ.get("KB_OPTIMIZE_REPORT", "reports/optimization_report.md")
SCHEDULE_PATH = os.environ.get("KB_NIGHTLY_SCHEDULE", "data/knowledge/nightly_jobs.json")

MIN_FREQUENCY_DEFAULT = 10
MAX_CV_DEFAULT = 0.35          # coefficient-of-variation ceiling for "low variance"
TOP_N_DEFAULT = 20

MIN_SUCCESS_COUNT_DEFAULT = 5  # traces required before a task_type gets a recipe
NEAR_MISS_TOKEN_FACTOR = 2.0   # near-miss when tokens > 2x median


# --------------------------------------------------------------------------- #
# Signatures
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class Step:
    """One ordered tool call inside a recipe."""

    tool: str
    params: Dict[str, Any] = field(default_factory=dict)
    optional: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {"tool": self.tool, "params": self.params, "optional": self.optional}

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "Step":
        return cls(
            tool=str(raw["tool"]),
            params=dict(raw.get("params") or {}),
            optional=bool(raw.get("optional", False)),
        )


@dataclass
class Signature:
    """A recurring task shape extracted from raw task logs."""

    signature_id: str
    fingerprint: str
    tools: Tuple[str, ...]
    param_slots: Tuple[str, ...]
    count: int
    mean_duration: float
    mean_tokens: float
    duration_cv: float
    token_cv: float
    example_params: Dict[str, Any] = field(default_factory=dict)

    def to_row(self) -> Dict[str, Any]:
        return {
            "signature_id": self.signature_id,
            "tools": list(self.tools),
            "count": self.count,
            "mean_duration": round(self.mean_duration, 3),
            "mean_tokens": round(self.mean_tokens, 1),
            "duration_cv": round(self.duration_cv, 3),
            "token_cv": round(self.token_cv, 3),
        }


def _normalize(value: Any) -> Any:
    """Collapse volatile values so structurally identical calls hash alike."""
    if isinstance(value, str):
        return "<str>"
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return "<num>"
    if isinstance(value, (list, tuple)):
        return "<list>"
    if isinstance(value, dict):
        return "<dict>"
    return "<any>"


def signature_from_record(record: Dict[str, Any]) -> Optional[Signature]:
    """Derive a signature from one raw task record (tool trace + timings)."""
    trace = record.get("tool_calls") or record.get("trace") or []
    if not trace:
        return None

    tools: List[str] = []
    slots: List[str] = []
    for call in trace:
        tool = str(call.get("tool") or call.get("name") or "")
        if not tool:
            continue
        tools.append(tool)
        for key in sorted((call.get("params") or {}).keys()):
            slots.append(f"{tool}.{key}")

    if not tools:
        return None

    fingerprint = json.dumps({"tools": tools, "slots": sorted(set(slots))}, sort_keys=True)
    digest = hashlib.sha1(fingerprint.encode("utf-8")).hexdigest()[:12]

    return Signature(
        signature_id=f"sig