"""Lightweight verification agent for the task runner.

Samples a deterministic 5% of successful tasks (stratified by ``task_type``),
re-checks each sampled output against a per-task-type checklist, records
mismatches as ``silent_failures`` with an expected-vs-observed diff, and
auto-scales the sample rate to 20% for any task_type whose silent-failure
rate exceeds 2%.

Also provides the ``kb verify report --window 7d`` surface.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

BASE_SAMPLE_RATE = 0.05
ESCALATED_SAMPLE_RATE = 0.20
ESCALATION_THRESHOLD = 0.02  # silent-failure rate that triggers escalation
MIN_SAMPLE_PER_STRATUM = 1
STATE_PATH = Path(".kb/verifier_state.json")
FAILURES_PATH = Path(".kb/silent_failures.jsonl")

# --------------------------------------------------------------------------
# Per-task-type checklists
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Checklist:
    """A named set of checks applied to a task output."""

    required_fields: Sequence[str] = ()
    forbid_patterns: Sequence[str] = ("TODO", "TBD", "FIXME", "<placeholder>", "XXX")
    require_assertions_match: bool = True
    require_side_effects: bool = True
    max_output_bytes: int = 1 << 20  # anything larger is treated as suspect

    def check_names(self) -> List[str]:
        names = ["required_fields", "no_placeholder_text", "not_truncated"]
        if self.require_assertions_match:
            names.append("assertions_match_input")
        if self.require_side_effects:
            names.append("side_effects_confirmed")
        return names


DEFAULT_CHECKLISTS: Dict[str, Checklist] = {
    "summarize": Checklist(required_fields=("summary", "source_ids"), require_side_effects=False),
    "extract": Checklist(required_fields=("records", "schema"), require_side_effects=False),
    "transform": Checklist(required_fields=("output", "row_count"), require_side_effects=True),
    "write_file": Checklist(required_fields=("path", "bytes_written"), require_side_effects=True),
    "send_message": Checklist(required_fields=("channel", "message_id"), require_side_effects=True),
    "code_edit": Checklist(required_fields=("patch", "files_touched"), require_side_effects=True),
    "default": Checklist(require_side_effects=False),
}


def checklist_for(task_type: str) -> Checklist:
    return DEFAULT_CHECKLISTS.get(task_type, DEFAULT_CHECKLISTS["default"])


# --------------------------------------------------------------------------
# Deterministic sampling
# --------------------------------------------------------------------------


def sample_key(task_id: str, salt: str = "kb-verifier-v1") -> float:
    """Map a task_id to a stable float in [0, 1) for reproducible sampling."""
    digest = hashlib.blake2b(f"{salt}:{task_id}".encode("utf-8"), digest_size=8).digest()
    return int.from_bytes(digest, "big") / float(1 << 64)


def should_sample(task_id: str, task_type: str, rates: Mapping[str, float]) -> bool:
    rate = rates.get(task_type, BASE_SAMPLE_RATE)
    return sample_key(task_id) < rate


def stratify(tasks: Sequence[Mapping[str, Any]]) -> Dict[str, List[Mapping[str, Any]]]:
    strata: Dict[str, List[Mapping[str, Any]]] = {}
    for task in tasks:
        strata.setdefault(str(task.get("task_type", "default")), []).append(task)
    return strata


def select_sample(
    tasks: Sequence[Mapping[str, Any]], rates: Mapping[str, float]
) -> List[Mapping[str, Any]]:
    """Deterministic stratified sample: per stratum, take all tasks whose key < rate."""
    selected: List[Mapping[str, Any]] = []
    for _task_type, bucket in sorted(stratify(tasks).items()):
        bucket = sorted(bucket, key=lambda t: str(t.get("task_id", "")))
        rate = rates.get(_task_type, BASE_SAMPLE_RATE)
        hits = [t for t in bucket if sample_key(str(t["task_id"])) < rate]
        if not hits and bucket:
            # guarantee at least one observation per stratum per window
            hits = [bucket[0]]
        selected.extend(hits)
    return selected


# --------------------------------------------------------------------------
# Verification
# --------------------------------------------------------------------------


@dataclass
class Failure:
    task_id: str
    task_type: str
    check: str
    expected: Any
    observed: Any
    diff: str
    ts: str
    window: str = "7d"

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True)


@dataclass
class VerificationResult:
    task_id: str
    task_type: str
    passed: bool
    failures: List[Failure] = field(default_factory=list)


def _diff(expected: Any, observed: Any) -> str:
    return f"expected={expected!r} observed={observed!r}"


def _read_back(side_effect: Mapping[str, Any]) -> Mapping[str, Any]:
    """Confirm a side effect via a read-back call (file read, message fetch)."""
    kind = side_effect.get("kind")
    if kind == "file":
        path = Path(str(side_effect.get("path", "")))
        if not path.exists():
            return {"ok": False, "reason": "missing_file", "path": str(path)}
        return {"ok": True, "bytes": path.stat().st_size}
    if kind == "message":
        store = side_effect.get("store", {})
        mid = str(side_effect.get("message_id", ""))
        return {"ok": mid in store, "reason": "not_found" if mid not in store else None}
    return {"ok": False, "reason": "unknown_side_effect_kind"}


def verify_task(task: Mapping[str, Any], checker: Optional[Callable] = None) -> VerificationResult:
    task_id = str(task.get("task_id", ""))
    task_type = str(task.get("task_type", "default"))
    cl = checklist_for(task_type)
    output: Mapping[str, Any] = task.get("output") or {}
    failures: List[Failure] = []
    ts = datetime.now(timezone.utc).isoformat()

    def fail(check: str, expected: Any, observed: Any) -> None:
        failures.append(Failure(task_id, task_type, check, expected, observed, _diff(expected, observed), ts))

    # 1. required fields present
    missing = [f for f in cl.required_fields if f not in output or output.get(f) in (None, "")]
    if missing:
        fail("required_fields", list(cl.required_fields), missing)

    # 2. no placeholder / TODO text
    blob = json.dumps(output, sort_keys=True, default=str)
    found = [p for p in cl.forbid_patterns if p.lower() in blob.lower()]
    if found:
        fail("no_placeholder_text", [], found)

    # 3. no truncated output
    truncated = bool(output.get("truncated")) or len(blob) > cl.max_output_bytes
    if truncated:
        fail("not_truncated", f"<= {cl.max_output_bytes} bytes", len(blob))

    # 4. assertions in the output actually match the input
    if cl.require_assertions_match:
        assertions = output.get("assertions") or []
        input_data = task.get("input") or {}
        for a in assertions:
            field_name = a.get("field")
            claimed = a.get("value")
            actual = input_data.get(field_name) if isinstance(input_data, Mapping) else None
            if claimed != actual:
                fail("assertions_match_input", {"field": field_name, "value": claimed},
                     {"field": field_name, "value": actual})

    # 5. side effects confirmed via read-back
    if cl.require_side_effects:
        for se in output.get("side_effects") or []:
            rb = _read_back(se)
            if not rb.get("ok"):
                fail("side_effects_confirmed",