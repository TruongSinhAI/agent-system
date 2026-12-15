"""Task-log template extraction, storage, and template-first planning.

Clusters today's task logs by normalized ``tool_sequence`` and emits a
parameterized template for every cluster whose size is at least
``MIN_CLUSTER_SIZE``.  The planner consults these templates before falling
back to full planning.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

try:  # PyYAML is optional; fall back to a minimal emitter/parser.
    import yaml  # type: ignore
except Exception:  # pragma: no cover
    yaml = None  # type: ignore

TEMPLATE_DIR = Path("templates/auto")
LOG_DIR = Path("logs/tasks")
MIN_CLUSTER_SIZE = 10
SLOT_NAME_RE = re.compile(r"^[a-z0-9_]+$")
NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


# --------------------------------------------------------------------------
# normalization
# --------------------------------------------------------------------------
def normalize_tool_name(name: str) -> str:
    """Lower-case, strip version suffixes and vendor prefixes."""
    cleaned = (name or "").strip().lower()
    cleaned = re.sub(r"[:._-]v\d+$", "", cleaned)
    cleaned = re.sub(r"^(tool|fn|func)[._-]", "", cleaned)
    return NON_ALNUM_RE.sub("_", cleaned).strip("_")


def normalize_params(params: Mapping[str, Any]) -> Dict[str, Any]:
    """Drop volatile keys and coerce values to a comparable form."""
    volatile = {"ts", "timestamp", "trace_id", "request_id", "uuid", "nonce"}
    out: Dict[str, Any] = {}
    for key, value in sorted((params or {}).items()):
        if key.lower() in volatile:
            continue
        if isinstance(value, str):
            value = value.strip()
        out[key] = value
    return out


def normalize_tool_sequence(sequence: Sequence[Mapping[str, Any]]) -> str:
    """Signature of a tool sequence: normalized names joined by ``>``."""
    names = [normalize_tool_name(step.get("tool", "")) for step in sequence]
    return ">".join(n for n in names if n)


def signature_from_sequence(sequence: str) -> str:
    """Filesystem-safe template signature derived from a tool sequence."""
    slug = NON_ALNUM_RE.sub("_", sequence.lower()).strip("_")
    slug = re.sub(r"_+", "_", slug)
    if len(slug) > 80:
        slug = slug[:80].rstrip("_")
    return slug or "unnamed"


# --------------------------------------------------------------------------
# slot inference
# --------------------------------------------------------------------------
def infer_slots(
    sequence: Sequence[Mapping[str, Any]],
) -> Dict[str, Dict[str, Any]]:
    """Infer ``{{slots}}`` from parameters that vary inside the cluster."""
    per_step: List[Dict[str, set]] = []
    for step in sequence:
        values: Dict[str, set] = defaultdict(set)
        for key, value in normalize_params(step.get("params", {})).items():
            values[key].add(json.dumps(value, sort_keys=True, default=str))
        per_step.append(dict(values))

    slots: Dict[str, Dict[str, Any]] = {}
    for index, values in enumerate(per_step):
        for key, distinct in values.items():
            if len(distinct) < 2:
                continue
            name = f"step{index}_{NON_ALNUM_RE.sub('_', key.lower()).strip('_')}"
            if not SLOT_NAME_RE.match(name):
                continue
            samples = sorted(distinct)
            slots[name] = {
                "step": index,
                "param": key,
                "cardinality": len(distinct),
                "examples": [json.loads(s) for s in samples[:3]],
            }
    return slots


def render_sequence(
    sequence: Sequence[Mapping[str, Any]], slots: Mapping[str, Mapping[str, Any]]
) -> List[Dict[str, Any]]:
    """Fixed tool sequence with varying params replaced by ``{{slots}}``."""
    by_step: Dict[int, List[str]] = defaultdict(list)
    for name, meta in slots.items():
        by_step[int(meta["step"])].append(name)

    rendered: List[Dict[str, Any]] = []
    for index, step in enumerate(sequence):
        params = normalize_params(step.get("params", {}))
        fixed = {k: v for k, v in params.items() if k not in by_step.get(index, [])}
        rendered.append(
            {
                "tool": normalize_tool_name(step.get("tool", "")),
                "params": fixed,
                "slots": sorted(by_step.get(index, [])),
            }
        )
    return rendered


# --------------------------------------------------------------------------
# template model
# --------------------------------------------------------------------------
@dataclass
class Template:
    signature: str
    tool_sequence: str
    steps: List[Dict[str, Any]]
    slots: Dict[str, Dict[str, Any]]
    hit_count: int = 0
    last_used: str = ""
    created_at: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "signature": self.signature,
            "tool_sequence": self.tool_sequence,
            "steps": self.steps,
            "slots": self.slots,
            "hit_count": self.hit_count,
            "last_used": self.last_used,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Template":
        return cls(
            signature=str(data.get("signature", "")),
            tool_sequence=str(data.get("tool_sequence", "")),
            steps=list(data.get("steps", []) or []),
            slots=dict(data.get("slots", {}) or {}),
            hit_count=int(data.get("hit_count", 0) or 0),
            last_used=str(data.get("last_used", "") or ""),
            created_at=str(data.get("created_at", "") or ""),
        )

    def apply(self, bindings: Mapping[str, Any]) -> List[Dict[str, Any]]:
        """Materialize a concrete plan from slot bindings."""
        out: List[Dict[str, Any]] = []
        for step in self.steps:
            params = dict(step.get("params", {}) or {})
            for name in step.get("slots", []) or []:
                if name in bindings:
                    params[name] = bindings[name]
            out.append({"tool": step["tool"], "params": params})
        return out


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


# --------------------------------------------------------------------------
# io helpers
# --------------------------------------------------------------------------
def dump_yaml(data: Mapping[str, Any]) -> str:
    if yaml is not None:
        return yaml.safe_dump(dict(data), sort_keys=False, default_flow_style=False)
    return json.dumps(dict(data), indent=2, sort_keys=False)


def load_yaml(path: Path) -> Dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    if yaml is not None:
        return yaml.safe_load(text) or {}
    return json.loads(text)


def iter_today_logs(log_dir: Path = LOG_DIR) -> Iterable[Dict[str, Any]]:
    today = datetime.now(timezone.utc).date()
    if not log_dir.exists():
        return
    for path in sorted(log_dir.glob("*.jsonl")):
        stamp = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).date()
        if stamp != today:
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(record, dict):
                yield record


# --------------------------------------------------------------------------
# extraction
# --------------------------------------------------------------------------
def cluster_logs(
    logs: Iterable[Mapping[str, Any]]
) -> Dict[str, List[Dict[str, Any]]]:
    clusters: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for record