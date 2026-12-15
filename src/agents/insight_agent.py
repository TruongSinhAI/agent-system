#!/usr/bin/env python3
"""Nightly insight agent.

Invoked as::

    insight run [--sample 50]

Samples N successful tasks from the last 24 hours, diffs their tool sequences
against ``knowledge/base.jsonl``, and emits three artifacts:

1. candidate knowledge entries with confidence scores
   -> ``knowledge/candidates-YYYY-MM-DD.jsonl``
2. anomaly list (duration or token count > 2x class median)
   -> ``reports/anomalies-YYYY-MM-DD.jsonl``
3. markdown digest (throughput, top patterns, suggested rule changes)
   -> ``reports/digest-YYYY-MM-DD.md``

Also registered in the scheduler as a daily 02:00 job.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Iterator, Sequence

ROOT = Path(__file__).resolve().parents[1]
KNOWLEDGE_DIR = ROOT / "knowledge"
BASE_KNOWLEDGE = KNOWLEDGE_DIR / "base.jsonl"
REPORTS_DIR = ROOT / "reports"
TASKS_DB = ROOT / "state" / "tasks.jsonl"
SCHEDULER_FILE = ROOT / "scheduler.json"

DEFAULT_SAMPLE = 50
ANOMALY_MULTIPLIER = 2.0
MIN_CONFIDENCE = 0.6
SCHEDULER_JOB = {
    "name": "insight-agent",
    "command": "insight run --sample 50",
    "schedule": "0 2 * * *",  # daily at 02:00
    "timezone": "local",
}


# --------------------------------------------------------------------------- #
# data model
# --------------------------------------------------------------------------- #
@dataclass
class Task:
    task_id: str
    started_at: datetime
    duration_s: float
    tokens: int
    status: str
    tools: list[str] = field(default_factory=list)
    klass: str = "default"

    @property
    def signature(self) -> str:
        return "->".join(self.tools)

    @classmethod
    def parse(cls, raw: dict) -> "Task":
        return cls(
            task_id=raw["task_id"],
            started_at=_parse_ts(raw["started_at"]),
            duration_s=float(raw.get("duration_s", 0.0)),
            tokens=int(raw.get("tokens", 0)),
            status=raw.get("status", "unknown"),
            tools=list(raw.get("tools", [])),
            klass=raw.get("class", "default"),
        )


def _parse_ts(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


# --------------------------------------------------------------------------- #
# io helpers
# --------------------------------------------------------------------------- #
def _read_jsonl(path: Path) -> Iterator[dict]:
    if not path.exists():
        return
    with path.open() as fh:
        for line in fh:
            line = line.strip()
            if line:
                yield json.loads(line)


def _write_jsonl(path: Path, rows: Iterable[dict]) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with path.open("w") as fh:
        for row in rows:
            fh.write(json.dumps(row, sort_keys=True) + "\n")
            count += 1
    return count


# --------------------------------------------------------------------------- #
# sampling
# --------------------------------------------------------------------------- #
def load_window(hours: int = 24) -> list[Task]:
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    tasks = [
        Task.parse(raw)
        for raw in _read_jsonl(TASKS_DB)
        if _parse_ts(raw["started_at"]) >= cutoff
    ]
    tasks.sort(key=lambda t: t.started_at)
    return tasks


def sample_successes(tasks: Sequence[Task], n: int) -> list[Task]:
    successes = [t for t in tasks if t.status == "success"]
    if n <= 0 or len(successes) <= n:
        return successes
    step = len(successes) / n
    return [successes[int(i * step)] for i in range(n)]


# --------------------------------------------------------------------------- #
# knowledge diff
# --------------------------------------------------------------------------- #
def known_signatures() -> set[str]:
    sigs = set()
    for entry in _read_jsonl(BASE_KNOWLEDGE):
        sig = entry.get("signature") or "->".join(entry.get("tools", []))
        if sig:
            sigs.add(sig)
    return sigs


def candidate_entries(sample: Sequence[Task], known: set[str]) -> list[dict]:
    counts: Counter[str] = Counter(t.signature for t in sample)
    total = max(len(sample), 1)
    out = []
    for sig, hits in counts.most_common():
        if sig in known:
            continue
        frequency = hits / total
        confidence = round(min(0.99, 0.4 + 0.6 * frequency), 3)
        if confidence < MIN_CONFIDENCE:
            continue
        out.append(
            {
                "signature": sig,
                "tools": sig.split("->"),
                "observations": hits,
                "frequency": round(frequency, 4),
                "confidence": confidence,
                "source": "insight-agent",
                "generated_at": datetime.now(timezone.utc).isoformat(),
            }
        )
    return out


# --------------------------------------------------------------------------- #
# anomalies
# --------------------------------------------------------------------------- #
def class_medians(tasks: Sequence[Task]) -> dict[str, dict[str, float]]:
    by_class: dict[str, list[Task]] = defaultdict(list)
    for t in tasks:
        by_class[t.klass].append(t)
    medians = {}
    for klass, group in by_class.items():
        medians[klass] = {
            "duration_s": statistics.median(t.duration_s for t in group) or 0.0,
            "tokens": float(statistics.median(t.tokens for t in group) or 0),
        }
    return medians


def anomalies(tasks: Sequence[Task], medians: dict[str, dict[str, float]]) -> list[dict]:
    out = []
    for t in tasks:
        med = medians.get(t.klass, {"duration_s": 0.0, "tokens": 0.0})
        reasons = []
        if med["duration_s"] and t.duration_s > ANOMALY_MULTIPLIER * med["duration_s"]:
            reasons.append(f"duration {t.duration_s:.1f}s > {ANOMALY_MULTIPLIER:g}x median {med['duration_s']:.1f}s")
        if med["tokens"] and t.tokens > ANOMALY_MULTIPLIER * med["tokens"]:
            reasons.append(f"tokens {t.tokens} > {ANOMALY_MULTIPLIER:g}x median {int(med['tokens'])}")
        if reasons:
            out.append(
                {
                    "task_id": t.task_id,
                    "class": t.klass,
                    "duration_s": t.duration_s,
                    "tokens": t.tokens,
                    "median_duration_s": round(med["duration_s"], 2),
                    "median_tokens": int(med["tokens"]),
                    "reasons": reasons,
                }
            )
    return out


# --------------------------------------------------------------------------- #
# digest
# --------------------------------------------------------------------------- #
def suggested_rules(sample: Sequence[Task], candidates: list[dict], anom: list[dict]) -> list[str]:
    rules = []
    for cand in candidates[:3]:
        rules.append(f"Promote pattern `{cand['signature']}` (confidence {cand['confidence']}).")
    by_class = Counter(a["class"] for a in anom)
    for klass, n in by_class.most_common(3):
        rules.append(f"Add retry/backoff guard for class `{klass}` ({n} anomalies).")
    if not rules:
        rules.append("No rule changes suggested; patterns stable.")
    return rules


def render_digest(day: str, sample: Sequence[Task], total: int,
                 candidates: list[dict], anom: list[dict]) -> str:
    patterns = Counter(t.signature for t in sample)
    lines = [
        f"# Insight digest — {day}",
        "",
        "## Throughput",
        f"- Tasks in last 