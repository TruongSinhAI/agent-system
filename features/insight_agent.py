"""InsightAgent — nightly digest generator.

Reads the day's task log plus ``metrics/daily.jsonl`` and emits a structured
digest to ``reports/YYYY-MM-DD.md``.

Digest sections:
  1. Top 10 repeated task signatures with counts.
  2. Signatures seen >= ``KB_THRESHOLD`` times that are not yet in the
     knowledge base.
  3. p95 duration outliers, with the offending ``task_type``.
  4. Three proposed rule or prompt changes, ranked by estimated
     task-volume impact.

CLI:
    insight run  [--date YYYY-MM-DD] [--dry-run]
    insight show [--date YYYY-MM-DD]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Iterable, Iterator, Sequence

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

ROOT = Path(os.environ.get("INSIGHT_ROOT", Path.cwd()))
TASK_LOG = ROOT / "logs" / "tasks.jsonl"
METRICS = ROOT / "metrics" / "daily.jsonl"
KNOWLEDGE_BASE = ROOT / "knowledge" / "signatures.json"
REPORT_DIR = ROOT / "reports"

TOP_N_SIGNATURES = 10
KB_THRESHOLD = 20
OUTLIER_QUANTILE = 0.95
PROPOSAL_COUNT = 3
SIGNATURE_TOKEN_LIMIT = 6


# --------------------------------------------------------------------------
# Signatures
# --------------------------------------------------------------------------

_TOKEN_RE = re.compile(r"[a-z0-9_]+")
_NUM_RE = re.compile(r"\b\d+(\.\d+)?\b")
_UUID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"
)


def normalize(text: str) -> str:
    """Lowercase, strip ids/numbers, collapse whitespace."""
    text = _UUID_RE.sub("<id>", text or "")
    text = _NUM_RE.sub("<n>", text)
    text = text.lower()
    text = re.sub(r"\s+", " ", text).strip()
    return text


def signature_of(record: dict) -> str:
    """Stable task signature: first N normalized tokens of the task prompt."""
    raw = record.get("prompt") or record.get("instruction") or record.get("task") or ""
    tokens = _TOKEN_RE.findall(normalize(raw))
    if not tokens:
        tokens = ["<empty>"]
    return " ".join(tokens[:SIGNATURE_TOKEN_LIMIT])


# --------------------------------------------------------------------------
# Records
# --------------------------------------------------------------------------


@dataclass
class TaskRecord:
    ts: str
    task_type: str
    signature: str
    duration_s: float
    ok: bool
    raw: dict = field(repr=False, default_factory=dict)


def _read_jsonl(path: Path) -> Iterator[dict]:
    if not path.exists():
        return
    with path.open("r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                print(f"warn: {path}:{lineno} not JSON, skipped", file=sys.stderr)


def load_tasks(path: Path, day: date) -> list[TaskRecord]:
    out: list[TaskRecord] = []
    for rec in _read_jsonl(path):
        ts = str(rec.get("ts") or rec.get("timestamp") or "")
        try:
            stamp = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except (ValueError, AttributeError):
            continue
        if stamp.date() != day:
            continue
        try:
            duration = float(rec.get("duration_s") or rec.get("duration") or 0.0)
        except (TypeError, ValueError):
            duration = 0.0
        out.append(
            TaskRecord(
                ts=ts,
                task_type=str(rec.get("task_type") or "unknown"),
                signature=signature_of(rec),
                duration_s=duration,
                ok=bool(rec.get("ok", True)),
                raw=rec,
            )
        )
    return out


def load_kb(path: Path) -> set[str]:
    if not path.exists():
        return set()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return set()
    if isinstance(data, dict):
        data = data.get("signatures", [])
    return {str(s) for s in data}


# --------------------------------------------------------------------------
# Analysis
# --------------------------------------------------------------------------


def top_signatures(records: Sequence[TaskRecord], n: int = TOP_N_SIGNATURES):
    counts = Counter(r.signature for r in records)
    return counts.most_common(n)


def missing_from_kb(records: Sequence[TaskRecord], kb: set[str], threshold: int = KB_THRESHOLD):
    counts = Counter(r.signature for r in records)
    return sorted(
        ((sig, c) for sig, c in counts.items() if c >= threshold and sig not in kb),
        key=lambda kv: -kv[1],
    )


def p95(values: Sequence[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, int(round(OUTLIER_QUANTILE * (len(ordered) - 1))))
    return ordered[idx]


def duration_outliers(records: Sequence[TaskRecord]):
    """Return (threshold, [(record, ratio), ...]) for records above p95."""
    durations = [r.duration_s for r in records if r.duration_s > 0]
    threshold = p95(durations)
    if threshold <= 0:
        return threshold, []
    by_type: dict[str, list[float]] = defaultdict(list)
    for r in records:
        if r.duration_s > 0:
            by_type[r.task_type].append(r.duration_s)
    medians = {t: statistics.median(v) for t, v in by_type.items() if v}
    outliers = [
        (r, r.duration_s / medians.get(r.task_type, r.duration_s))
        for r in records
        if r.duration_s > threshold
    ]
    outliers.sort(key=lambda pair: -pair[1])
    return threshold, outliers


def propose_changes(
    records: Sequence[TaskRecord],
    top: Sequence[tuple[str, int]],
    missing: Sequence[tuple[str, int]],
    outliers: Sequence[tuple[TaskRecord, float]],
    total: int,
) -> list[dict]:
    """Three rule/prompt changes ranked by estimated task-volume impact."""
    total = max(total, 1)
    proposals: list[dict] = []

    if top:
        sig, count = top[0]
        share = count / total
        proposals.append(
            {
                "kind": "rule",
                "title": f"Add a cached rule for signature {sig!r}",
                "detail": (
                    f"{count} tasks ({share:.1%} of the day) collapse to one "
                    "signature; serve it from a cached rule instead of a full "
                    "agent turn."
                ),
                "estimated_impact": int(count * 0.8),
                "evidence": {"signature": sig, "count": count},
            }
        )

    if missing:
        sig, count = missing[0]
        proposals.append(
            {
                "kind": "prompt",
                "title": f"Promote {sig!r} into the knowledge base prompt set",
                "detail": (
                    f"Seen {count} times (>= {KB_THRESHOLD}) and absent from the "
                    "KB; adding it removes