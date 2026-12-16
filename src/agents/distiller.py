"""Nightly distillation agent.

Invoked by:  python -m src.cli distill --window 24h

Reads raw interaction records from ``knowledge/base.jsonl``, groups them by
``task_signature``, keeps only signatures observed at least ``MIN_SIGNATURE_COUNT``
times, and writes one distilled rule per surviving signature to
``knowledge/distilled.jsonl``.

Rules are deduplicated by signature hash and the output file is capped at
``MAX_RULES`` (500) highest-frequency signatures so the working set stays small
enough to be loaded into future prompts.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

BASE_PATH = Path("knowledge/base.jsonl")
DISTILLED_PATH = Path("knowledge/distilled.jsonl")

MIN_SIGNATURE_COUNT = 3
MAX_RULES = 500
DEFAULT_WINDOW = "24h"

_WINDOW_RE = re.compile(r"^\s*(\d+)\s*([smhd])\s*$", re.IGNORECASE)
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


# --------------------------------------------------------------------------- #
# window parsing
# --------------------------------------------------------------------------- #
def parse_window(spec: str) -> timedelta:
    """Parse a window spec such as ``24h``, ``30m``, ``7d`` into a timedelta."""
    match = _WINDOW_RE.match(spec or "")
    if not match:
        raise ValueError(f"invalid window spec: {spec!r} (expected e.g. '24h')")
    amount, unit = int(match.group(1)), match.group(2).lower()
    return timedelta(seconds=amount * _UNIT_SECONDS[unit])


# --------------------------------------------------------------------------- #
# record helpers
# --------------------------------------------------------------------------- #
def _parse_ts(value: Any) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    text = str(value).strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _tool_sequence(record: Dict[str, Any]) -> List[str]:
    steps = record.get("tool_sequence") or record.get("tools") or []
    if isinstance(steps, str):
        return [steps]
    out: List[str] = []
    for step in steps:
        if isinstance(step, dict):
            name = step.get("tool") or step.get("name")
            if name:
                out.append(str(name))
        elif step:
            out.append(str(step))
    return out


def signature_hash(signature: str) -> str:
    return hashlib.sha256(signature.encode("utf-8")).hexdigest()[:16]


def _p95(values: Sequence[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1)))))
    return float(ordered[idx])


def _mode(values: Iterable[str]) -> str:
    counts: Dict[str, int] = defaultdict(int)
    for value in values:
        if value:
            counts[value] += 1
    if not counts:
        return ""
    return max(counts.items(), key=lambda kv: (kv[1], kv[0]))[0]


# --------------------------------------------------------------------------- #
# iteration
# --------------------------------------------------------------------------- #
def iter_base(path: Path) -> Iterator[Dict[str, Any]]:
    if not path.exists():
        return
    with path.open("r", encoding="utf-8") as handle:
        for lineno, line in enumerate(handle, 1):
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                print(f"[distill] skipping malformed line {lineno} in {path}", file=sys.stderr)
                continue
            if isinstance(record, dict):
                yield record


def load_window(path: Path, cutoff: datetime) -> List[Dict[str, Any]]:
    kept: List[Dict[str, Any]] = []
    for record in iter_base(path):
        ts = _parse_ts(record.get("timestamp") or record.get("ts"))
        if ts is None or ts >= cutoff:
            kept.append(record)
    return kept


# --------------------------------------------------------------------------- #
# distillation
# --------------------------------------------------------------------------- #
@dataclass
class Group:
    signature: str
    prompts: List[str] = field(default_factory=list)
    sequences: List[List[str]] = field(default_factory=list)
    latencies: List[float] = field(default_factory=list)
    successes: int = 0
    samples: int = 0


def group_records(records: Iterable[Dict[str, Any]]) -> Dict[str, Group]:
    groups: Dict[str, Group] = {}
    for record in records:
        signature = str(record.get("task_signature") or "").strip()
        if not signature:
            continue
        group = groups.setdefault(signature, Group(signature=signature))
        group.samples += 1
        prompt = str(record.get("prompt") or record.get("canonical_prompt") or "")
        if prompt:
            group.prompts.append(prompt)
        group.sequences.append(_tool_sequence(record))
        latency = record.get("latency_ms")
        if isinstance(latency, (int, float)):
            group.latencies.append(float(latency))
        if record.get("success") or record.get("ok"):
            group.successes += 1
    return groups


def build_rule(group: Group) -> Dict[str, Any]:
    return {
        "signature": group.signature,
        "signature_hash": signature_hash(group.signature),
        "canonical_prompt": _mode(group.prompts),
        "tool_sequence": _mode(["|".join(seq) for seq in group.sequences]).split("|")
        if _mode(["|".join(seq) for seq in group.sequences])
        else [],
        "avg_latency_ms": round(sum(group.latencies) / len(group.latencies), 2)
        if group.latencies
        else 0.0,
        "p95_latency_ms": round(_p95(group.latencies), 2),
        "success_count": group.successes,
        "sample_count": group.samples,
    }


def distill(
    base_path: Path = BASE_PATH,
    out_path: Path = DISTILLED_PATH,
    window: str = DEFAULT_WINDOW,
    min_count: int = MIN_SIGNATURE_COUNT,
    max_rules: int = MAX_RULES,
    now: Optional[datetime] = None,
) -> int:
    """Run one distillation pass; returns the number of rules written."""
    now = now or datetime.now(tz=timezone.utc)
    cutoff = now - parse_window(window)

    records = load_window(base_path, cutoff)
    groups = group_records(records)

    rules: List[Dict[str, Any]] = []
    seen_hashes: set[str] = set()
    for signature in sorted(groups):
        group = groups[