"""Success pattern miner — the mirror of failure analysis.

Scans ``raw_tasks.jsonl`` for high-frequency, low-variance task signatures and
promotes them into executable playbooks: a named, parameterized recipe
(ordered tool-call sequence + validated params) persisted to
``data/knowledge/playbooks.json``.

Wired into the planner so a matched signature short-circuits reasoning and
replays the recipe directly, falling back to full planning on any step error.

CLI:
    kb playbooks --min-frequency 10
    kb promote <signature_id>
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

MIN_FREQUENCY_DEFAULT = 10
MAX_CV_DEFAULT = 0.35          # coefficient-of-variation ceiling for "low variance"
TOP_N_DEFAULT = 20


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
        signature_id=f"sig-{digest}",
        fingerprint=fingerprint,
        tools=tuple(tools),
        param_slots=tuple(sorted(set(slots))),
        count=1,
        mean_duration=float(record.get("duration_ms") or record.get("duration") or 0.0),
        mean_tokens=float(record.get("tokens") or record.get("token_cost") or 0.0),
        duration_cv=0.0,
        token_cv=0.0,
        example_params=dict((trace[0].get("params") or {})),
    )


def iter_raw_tasks(path: str = RAW_TASKS_PATH) -> Iterator[Dict[str, Any]]:
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as handle:
        for lineno, line in enumerate(handle, 1):
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                print(f"warn: skipping malformed line {lineno} in {path}", file=sys.stderr)


def mine(
    min_frequency: int = MIN_FREQUENCY_DEFAULT,
    max_cv: float = MAX_CV_DEFAULT,
    path: str = RAW_TASKS_PATH,
) -> List[Signature]:
    """Aggregate raw tasks into low-variance, high-frequency signatures."""
    buckets: Dict[str, List[Signature]] = {}
    for record in iter_raw_tasks(path):
        sig = signature_from_record(record)
        if sig is not None:
            buckets.setdefault(sig.signature_id, []).append(sig)

    mined: List[Signature] = []
    for group in buckets.values():
        if len(group) < min_frequency:
            continue
        durations = [s.mean_duration for s in group]
        tokens = [s.mean_tokens for s in group]
        mean_dur = statistics.fmean(durations)
        mean_tok = statistics.fmean(tokens)
        dur_cv = (statistics.pstdev(durations) / mean_dur) if mean_dur > 0 else 0.0
        tok_cv = (statistics.pstdev(tokens) / mean_tok) if mean_tok > 0 else 0.0
        if dur_cv > max_cv or tok_cv > max_cv:
            continue
        head = group[0]
        mined.append(
            Signature(
                signature_id=head.signature_id,
                fingerprint=head.fingerprint,
                tools=head.tools,
                param_slots=head.param_slots,
                count=len(group),
                mean_duration=mean_dur,
                mean_tokens=mean_tok,
                duration_cv=dur_cv,
                token_cv=tok_cv,
                example_params=head.example_params,
            )
        )

    mined.sort(key=lambda s: (-s.count, s.signature_id))
    return mined


# --------------------------------------------------------------------------- #
# Playbook store
# --------------------------------------------------------------------------- #

def _load_store(path: str = PLAYBOOKS_PATH) -> Dict[str, Any]:
    if not os.path.exists(path):
        return {"version": 1, "playbooks": {}}
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def _save_store(store: Dict[str, Any], path: str = PLAYBOOKS_PATH) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(store, handle, indent=2, sort_keys=True)
    os.replace(tmp, path)


def promote(