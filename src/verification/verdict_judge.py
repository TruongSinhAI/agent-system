```python
"""Independent outcome verification for agent tasks.

An outcome verifier runs *after* every task and records a verdict that is
deliberately independent of the agent's own self-report:

    verdict in {"verified", "unverified", "contradicted"}

along with an ``evidence[]`` list carrying the concrete artefacts behind the
verdict: process exit codes, file diffs against the pre-task snapshot, and
re-executed assertion results.

A nightly job re-checks a 5% random sample of the tasks that the agent
reported as *success* and appends every disagreement to
``.system/quality/suspected_false_successes.jsonl``::

    python -m src.verification.verdict_judge --replay-last-24h

The disagreement count is surfaced in the daily summary as
``confirmed vs. assumed success``.
"""

from __future__ import annotations

import argparse
import dataclasses
import difflib
import hashlib
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------

VERIFIED = "verified"
UNVERIFIED = "unverified"
CONTRADICTED = "contradicted"
VERDICTS: Tuple[str, ...] = (VERIFIED, UNVERIFIED, CONTRADICTED)

REPO_ROOT = Path(__file__).resolve().parents[2]
SYSTEM_DIR = REPO_ROOT / ".system"
QUALITY_DIR = SYSTEM_DIR / "quality"
TASK_LOG = QUALITY_DIR / "tasks.jsonl"
SNAPSHOT_DIR = QUALITY_DIR / "snapshots"
DISAGREEMENTS = QUALITY_DIR / "suspected_false_successes.jsonl"
DAILY_SUMMARY = QUALITY_DIR / "daily_summary.json"

SAMPLE_FRACTION = 0.05
REPLAY_WINDOW_HOURS = 24
MAX_EVIDENCE_ITEMS = 200


# --------------------------------------------------------------------------
# Evidence
# --------------------------------------------------------------------------


@dataclass
class Evidence:
    """One atomic piece of proof backing (or undermining) a verdict."""

    kind: str  # "exit_code" | "file_diff" | "assertion" | "artifact" | "note"
    detail: str
    passed: Optional[bool] = None
    data: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "kind": self.kind,
            "detail": self.detail,
            "passed": self.passed,
            "data": self.data,
        }


# --------------------------------------------------------------------------
# Verdict
# --------------------------------------------------------------------------


@dataclass
class Verdict:
    """Independent outcome verdict for a single task."""

    task_id: str
    verdict: str
    evidence: List[Evidence] = field(default_factory=list)
    self_report: Optional[str] = None
    judged_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )

    def __post_init__(self) -> None:
        if self.verdict not in VERDICTS:
            raise ValueError(
                f"verdict must be one of {VERDICTS}, got {self.verdict!r}"
            )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "verdict": self.verdict,
            "self_report": self.self_report,
            "judged_at": self.judged_at,
            "evidence": [e.to_dict() for e in self.evidence],
        }

    @property
    def disagrees_with_self_report(self) -> bool:
        return self.self_report == "success" and self.verdict != VERIFIED


# --------------------------------------------------------------------------
# Task store
# --------------------------------------------------------------------------


def _read_jsonl(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    rows: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return rows


def _append_jsonl(path: Path, row: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, sort_keys=True) + "\n")


def load_tasks(path: Path = TASK_LOG) -> List[Dict[str, Any]]:
    return _read_jsonl(path)


# --------------------------------------------------------------------------
# Snapshot / diff helpers
# --------------------------------------------------------------------------


def _iter_files(root: Path) -> Iterable[Path]:
    if not root.exists():
        return []
    return sorted(p for p in root.rglob("*") if p.is_file())


def _digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def take_snapshot(task_id: str, root: Path) -> Path:
    dest = SNAPSHOT_DIR / task_id
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True, exist_ok=True)
    for f in _iter_files(root):
        rel = f.relative_to(root)
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(f, target)
    return dest


def diff_against_snapshot(task_id: str, root: Path) -> List[Evidence]:
    snap = SNAPSHOT_DIR / task_id
    evidence: List[Evidence] = []
    if not snap.exists():
        evidence.append(
            Evidence(
                kind="file_diff",
                detail=f"no pre-task snapshot for {task_id}",
                passed=None,
            )
        )
        return evidence

    before = {p.relative_to(snap): _digest(p) for p in _iter_files(snap)}
    after = {p.relative_to(root): _digest(p) for p in _iter_files(root)}

    changed = [r for r in after if r in before and before[r] != after[r]]
    added = [r for r in after if r not in before]
    removed = [r for r in before if r not in after]

    for rel in (changed + added + removed)[:50]:
        old_path = snap / rel
        new_path = root / rel
        old_lines = (
            old_path.read_text(encoding="utf-8", errors="replace").splitlines()
            if old_path.exists()
            else []
        )
        new_lines = (
            new_path.read_text(encoding="utf-8", errors="replace").splitlines()
