```python
#!/usr/bin/env python3
"""Task trace ingestion + knowledge-base candidate extraction.

After every task completes, the task runner calls :func:`ingest_trace` from its
``finally`` block. Ingestion is fire-and-forget: it serializes the trace, runs
the extractor, and appends any candidate KB entries to ``knowledge/pending.jsonl``.
It never raises into the main path and never blocks it.

Extractor rules (either one emits a candidate):
  (a) the task type has occurred >= 3 times with near-identical structure
  (b) the task used >= 5 tool calls (non-obvious procedure worth codifying)

``score`` = frequency * avg_confidence.

CLI:
    kb promote <id>
    kb reject <id>
    kb list --pending
    kb auto-promote --min-score 0.7
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as _dt
import hashlib
import json
import os
import queue
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

TRACE_ROOT = Path(os.environ.get("KB_TRACE_ROOT", "traces"))
KB_ROOT = Path(os.environ.get("KB_KB_ROOT", "knowledge"))
PENDING_PATH = KB_ROOT / "pending.jsonl"
APPROVED_PATH = KB_ROOT / "approved.jsonl"
REJECTED_PATH = KB_ROOT / "rejected.jsonl"

STRUCTURE_REPEAT_THRESHOLD = 3   # rule (a): >= 3 near-identical occurrences
TOOLCALL_THRESHOLD = 5           # rule (b): >= 5 tool calls
AUTO_PROMOTE_MIN_SCORE = 0.7

# Two traces are "near-identical in structure" when their structural signature
# matches and their normalized tool-call sequences share this Jaccard similarity.
STRUCTURE_SIMILARITY = 0.9


# --------------------------------------------------------------------------- #
# Trace model
# --------------------------------------------------------------------------- #

@dataclass
class ToolCall:
    name: str
    args: Mapping[str, Any] = field(default_factory=dict)
    latency_ms: float = 0.0
    ok: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "args": dict(self.args),
            "latency_ms": round(self.latency_ms, 3),
            "ok": self.ok,
        }


@dataclass
class Trace:
    task_id: str
    task_type: str
    prompt: str
    final_output: str
    latency_ms: float
    token_count: int
    tool_calls: List[ToolCall] = field(default_factory=list)
    confidence: float = 0.0
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    meta: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "task_type": self.task_type,
            "prompt": self.prompt,
            "final_output": self.final_output,
            "latency_ms": round(self.latency_ms, 3),
            "token_count": self.token_count,
            "tool_calls": [tc.to_dict() for tc in self.tool_calls],
            "tool_call_count": len(self.tool_calls),
            "confidence": self.confidence,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "meta": self.meta,
        }

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> "Trace":
        return cls(
            task_id=d["task_id"],
            task_type=d.get("task_type", "unknown"),
            prompt=d.get("prompt", ""),
            final_output=d.get("final_output", ""),
            latency_ms=float(d.get("latency_ms", 0.0)),
            token_count=int(d.get("token_count", 0)),
            tool_calls=[ToolCall(**tc) for tc in d.get("tool_calls", [])],
            confidence=float(d.get("confidence", 0.0)),
            started_at=d.get("started_at"),
            finished_at=d.get("finished_at"),
            meta=d.get("meta", {}),
        )


# --------------------------------------------------------------------------- #
# Structural signature / similarity
# --------------------------------------------------------------------------- #

def structure_signature(trace: Trace) -> str:
    """Cheap, order-insensitive fingerprint of a trace's *shape*.

    Ignores prompt/output text; keeps task type, tool-call multiset, and coarse
    size buckets so that repeated procedures collapse to one signature.
    """
    tools = sorted(tc.name for tc in trace.tool_calls)
    shape = {
        "task_type": trace.task_type,
        "tools": tools,
        "latency_bucket": int(trace.latency_ms // 1000),
        "token_bucket": int(trace.token_count // 500),
    }
    blob = json.dumps(shape, sort_keys=True, separators=(",", ":"))
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()[:16]


def tool_sequence(trace: Trace) -> List[str]:
    return [tc.name for tc in trace.tool_calls]


def _jaccard(a: Sequence[str], b: Sequence[str]) -> float:
    sa, sb = set(a), set(b)
    if not sa and not sb:
        return 1.0
    union = sa | sb
    if not union:
        return 1.0
    return len(sa & sb) / len(union)


def near_identical(a: Trace, b: Trace) -> bool:
    if a.task_type != b.task_type:
        return False
    if structure_signature(a) != structure_signature(b):
        return False
    return _jaccard(tool_sequence(a), tool_sequence(b)) >= STRUCTURE_SIMILARITY


# --------------------------------------------------------------------------- #
# Trace persistence
# --------------------------------------------------------------------------- #

def trace_path(trace: Trace, root: Path = TRACE_ROOT) -> Path:
    day = (trace.finished_at or trace.started_at
           or _dt.datetime.now(_dt.timezone.utc).isoformat())[:10]
    d = root / day
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{trace.task_id}.json"


def write_trace(trace: Trace, root: Path = TRACE_ROOT) -> Path:
    p = trace_path(trace, root)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(trace.to_dict(), indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(p)
    return p


def iter_traces(root: Path = TRACE_ROOT) -> Iterable[Trace]:
    if not root.exists():
        return
    for day_dir in sorted(root.iterdir()):
        if not day_dir.is_dir():
            continue
        for f in sorted(day_dir.glob("*.json")):
            try:
                yield Trace.from_dict(json.loads(f.read_text(encoding="utf-8")))
            except (json.JSONDecodeError, KeyError, TypeError):
                continue


# --------------------------------------------------------------------------- #
# Candidate store (JSONL)
# --------------------------------------------------------------------------- #

@dataclass
class Candidate:
    id: str
    task_type: str
    title: str
    procedure: str
    score: float
    frequency: int
    avg_confidence: float
    rule: str
    created_at: str
    source_task_ids: List[str] = field(default_factory=list)
    status: str = "pending"

    def to_dict(self) -> Dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> "Candidate":
        known = {f.name for f in dataclasses.fields(cls)}
        return cls(**{k: v for k, v in d.items() if k in known})


def _read_jsonl(path: Path) -> List[Candidate]:
    if not path.exists():
        return []
    out: List[Candidate] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(Candidate.from_dict(json.loads(line)))
        except (json.JSONDecodeError, TypeError):
            continue
    return out


def _append_jsonl(path: Path, rec: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, sort_keys=True) + "\n