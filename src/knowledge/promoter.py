```python
"""Promotion pipeline for the auto-captured knowledge base.

Runs nightly, mines captured KB entries for repeatable patterns, and emits
promotion candidates that can be materialized into reusable templates.

Usage
-----
    python promote.py run                     # nightly mining pass
    python promote.py list --min-volume 20    # list candidates
    python promote.py apply <id>              # materialize + register handler
"""

from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import time
import uuid
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

KB_PATH = Path(os.environ.get("KB_PATH", "kb/entries.jsonl"))
PROPOSALS_DIR = Path(os.environ.get("PROPOSALS_DIR", "proposals"))
PROMOTIONS_FILE = PROPOSALS_DIR / "promotions.jsonl"
TEMPLATES_DIR = Path(os.environ.get("TEMPLATES_DIR", "templates"))

MIN_SEEN_COUNT = 20
DURATION_TOLERANCE = 0.10  # within 10% of the signature's own median


# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------


@dataclass
class PromotionCandidate:
    id: str
    task_signature: str
    seen_count: int
    total_time_saved_ms: int
    median_duration_ms: float
    template: str
    slots: List[str] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    applied: bool = False
    applied_at: Optional[float] = None

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True)


# --------------------------------------------------------------------------
# KB reading
# --------------------------------------------------------------------------


def read_kb(path: Path = KB_PATH) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    entries: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return entries


def group_by_signature(entries: Iterable[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for entry in entries:
        sig = entry.get("task_signature")
        if not sig:
            continue
        groups.setdefault(sig, []).append(entry)
    return groups


# --------------------------------------------------------------------------
# Template synthesis
# --------------------------------------------------------------------------

_SLOT_RE = re.compile(r"\{\{(\w+)\}\}")


def infer_slots(inputs: Sequence[Dict[str, Any]]) -> List[str]:
    """Infer parameterized slots by diffing captured input payloads."""
    if not inputs:
        return []
    baseline = inputs[0]
    slots: List[str] = []
    for key, value in baseline.items():
        if all(other.get(key) != value for other in inputs[1:]) or _looks_variable(key):
            slots.append(key)
    return slots


def _looks_variable(key: str) -> bool:
    return key.endswith("_id") or key in {"path", "url", "query", "name", "value"}


def render_template(signature: str, slots: Sequence[str]) -> str:
    body = signature
    for slot in slots:
        body = body.replace(slot, "{{%s}}" % slot)
    if _SLOT_RE.search(body) is None and slots:
        body = body + " " + " ".join("{{%s}}" % s for s in slots)
    return body


def total_time_saved(entries: Sequence[Dict[str, Any]]) -> int:
    return int(sum(float(e.get("duration_ms", 0) or 0) for e in entries))


# --------------------------------------------------------------------------
# Mining
# --------------------------------------------------------------------------


def mine(
    entries: Sequence[Dict[str, Any]],
    min_seen: int = MIN_SEEN_COUNT,
    tolerance: float = DURATION_TOLERANCE,
) -> List[PromotionCandidate]:
    candidates: List[PromotionCandidate] = []
    for sig, group in sorted(group_by_signature(entries).items()):
        if len(group) < min_seen:
            continue
        durations = [float(e.get("duration_ms", 0) or 0) for e in group]
        median = statistics.median(durations)
        if median <= 0:
            continue
        lo, hi = median * (1 - tolerance), median * (1 + tolerance)
        stable = [d for d in durations if lo <= d <= hi]
        if len(stable) < min_seen:
            continue
        stable_entries = [
            e for e in group if lo <= float(e.get("duration_ms", 0) or 0) <= hi
        ]
        slots = infer_slots([e.get("input", {}) or {} for e in stable_entries])
        candidates.append(
            PromotionCandidate(
                id=uuid.uuid4().hex[:12],
                task_signature=sig,
                seen_count=len(group),
                total_time_saved_ms=total_time_saved(stable_entries),
                median_duration_ms=round(median, 2),
                template=render_template(sig, slots),
                slots=slots,
            )
        )
    return candidates


def run_nightly() -> List[PromotionCandidate]:
    candidates = mine(read_kb())
    PROPOSALS_DIR.mkdir(parents=True, exist_ok=True)
    with PROMOTIONS_FILE.open("w", encoding="utf-8") as fh:
        for cand in candidates:
            fh.write(cand.to_json() + "\n")
    return candidates


# --------------------------------------------------------------------------
# Proposal store
# --------------------------------------------------------------------------


def load_candidates(path: Path = PROMOTIONS_FILE) -> List[PromotionCandidate]:
    if not path.exists():
        return []
    out: List[PromotionCandidate] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            out.append(PromotionCandidate(**json.loads(line)))
    return out


def save_candidates(cands: Sequence[PromotionCandidate], path: Path = PROMOTIONS_FILE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for cand in cands:
            fh.write(cand.to_json() + "\n")


def list_candidates(min_volume: int = MIN_SEEN_COUNT) -> List[PromotionCandidate]:
    return [c for c in load_candidates() if c.seen_count >= min_volume]


# --------------------------------------------------------------------------
# Apply: materialize template + register fast-path handler
# --------------------------------------------------------------------------


def materialize(cand: PromotionCandidate) -> Path:
    TEMPLATES_DIR.mkdir(parents=True, exist_ok=True)
    dest = TEMPLATES_DIR / ("%s.json" % cand.id)
    dest.write_text(
        json.dumps(
            {
                "id": cand.id,
                "task_signature": cand.task_signature,
                "template": cand.template,
                "slots": cand.slots,
            },
            indent=2,
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    return dest


def register_fast_path(cand: PromotionCandidate, executor: Any) -> None:
    """Register the materialized template as a fast-path handler."""
    register = getattr(executor, "register_fast_path", None)
    if register is None:
        raise RuntimeError("executor does not support fast-path registration")
    register(cand.task_signature, cand.template, cand.slots)


def apply_candidate(
    candidate_id: str, executor: Any = None, path: Path = PROMOTIONS_FILE
) -> PromotionCandidate:
    cands = load_candidates(path)
    for cand in cands:
        if cand.id != candidate_id:
            continue
        materialize(cand)
        if executor is not None:
            register_fast_path(cand, executor)
        cand.applied = True
        cand.applied_at = time.time()
        save_candidates(cands, path)
        return cand
    raise KeyError("no promotion candidate with id %r" % candidate_id)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="promote")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("run", help="nightly mining pass")

    p_list = sub.add_parser("list", help="list promotion candidates")
    p_list.add_argument("--