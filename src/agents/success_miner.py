```python
"""SuccessMiner — nightly mining of *successful* runs into reusable procedures.

There are no failures to learn from yet, so this agent mines only the runs that
succeeded. It clusters the day's tasks by a normalized signature, emits candidate
procedures for clusters that are both frequent and perfectly successful, scores
them, and parks them in ``knowledge/pending.yaml`` for human review. A candidate
that recurs on three separate days without human edits is auto-promoted into
``knowledge/base.yaml``.

Usage:
    python -m src.agents.success_miner            # mine today's log, write pending
    python -m src.agents.success_miner --dry-run  # print candidates, write nothing
    python -m src.agents.success_miner --promote <id>
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterable, Iterator

TASK_LOG = Path("logs/tasks.jsonl")
PENDING = Path("knowledge/pending.yaml")
BASE = Path("knowledge/base.yaml")

MIN_OCCURRENCES = 5
MIN_DAYS_FOR_AUTO_PROMOTION = 3
CONFIDENCE_OCCURRENCE_CAP = 20
CRON_SCHEDULE = "0 3 * * *"


# --------------------------------------------------------------------------- #
# Signatures                                                                  #
# --------------------------------------------------------------------------- #

def normalize(text: str) -> str:
    """Lowercase, collapse whitespace, strip punctuation for signature keys."""
    return " ".join("".join(c if c.isalnum() else " " for c in text.lower()).split())


def signature_of(record: dict[str, Any]) -> str:
    """task_type + sorted tool-call sequence, normalized."""
    task_type = normalize(str(record.get("task_type", "")))
    tools = sorted(
        normalize(str(t)) for t in record.get("tool_calls", []) if t
    )
    return f"{task_type}::{'>'.join(tools)}"


# --------------------------------------------------------------------------- #
# Records                                                                     #
# --------------------------------------------------------------------------- #

@dataclass
class Cluster:
    signature: str
    task_type: str
    tools: list[str]
    occurrences: int = 0
    successes: int = 0
    durations: list[float] = field(default_factory=list)
    days: set[str] = field(default_factory=set)
    example_ids: list[str] = field(default_factory=list)

    @property
    def success_rate(self) -> float:
        return self.successes / self.occurrences if self.occurrences else 0.0

    @property
    def mean_duration(self) -> float:
        return statistics.fmean(self.durations) if self.durations else 0.0

    @property
    def duration_variance(self) -> float:
        return statistics.pvariance(self.durations) if len(self.durations) > 1 else 0.0

    def confidence(self) -> float:
        mean = self.mean_duration
        if mean <= 0:
            return 0.0
        jitter = self.duration_variance / mean
        return min(1.0, self.occurrences / CONFIDENCE_OCCURRENCE_CAP) * (1.0 - jitter)


def read_records(path: Path = TASK_LOG) -> Iterator[dict[str, Any]]:
    if not path.exists():
        return
    with path.open(encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                print(f"[success_miner] skipping malformed line {lineno}", file=sys.stderr)


def cluster_records(records: Iterable[dict[str, Any]]) -> dict[str, Cluster]:
    clusters: dict[str, Cluster] = {}
    for rec in records:
        if not rec.get("success"):
            continue  # nothing to learn from failures yet
        sig = signature_of(rec)
        cluster = clusters.get(sig)
        if cluster is None:
            cluster = clusters[sig] = Cluster(
                signature=sig,
                task_type=str(rec.get("task_type", "")),
                tools=sorted(normalize(str(t)) for t in rec.get("tool_calls", []) if t),
            )
        cluster.occurrences += 1
        cluster.successes += 1
        duration = rec.get("duration_s")
        if isinstance(duration, (int, float)):
            cluster.durations.append(float(duration))
        day = str(rec.get("date", ""))[:10]
        if day:
            cluster.days.add(day)
        if rec.get("id"):
            cluster.example_ids.append(str(rec["id"]))
    return clusters


def steps_from_tools(tools: list[str]) -> list[dict[str, Any]]:
    return [{"step": i + 1, "tool": tool} for i, tool in enumerate(tools)]


def candidate_from_cluster(cluster: Cluster, today: str) -> dict[str, Any]:
    return {
        "id": f"cand-{cluster.signature[:12].replace(' ', '-')}-{today.replace('-', '')}",
        "signature": cluster.signature,
        "task_type": cluster.task_type,
        "steps": steps_from_tools(cluster.tools),
        "occurrences": cluster.occurrences,
        "success_rate": cluster.success_rate,
        "mean_duration_s": round(cluster.mean_duration, 3),
        "confidence": round(cluster.confidence(), 4),
        "days_seen": sorted(cluster.days),
        "first_seen": min(cluster.days) if cluster.days else today,
        "last_seen": max(cluster.days) if cluster.days else today,
        "status": "awaiting_review",
        "human_edits": 0,
        "source_examples": cluster.example_ids[:5],
    }


# --------------------------------------------------------------------------- #
# Persistence (minimal YAML, no third-party deps)                             #
# --------------------------------------------------------------------------- #

def _scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if value is None:
        return "null"
    return json.dumps(str(value))


def _dump(value: Any, indent: int = 0) -> list[str]:
    pad = "  " * indent
    if isinstance(value, dict):
        lines: list[str] = []
        for key, val in value.items():
            if isinstance(val, (dict, list)) and val:
                lines.append(f"{pad}{key}:")
                lines.extend(_dump(val, indent + 1))
            elif isinstance(val, list):
                lines.append(f"{pad}{key}: []")
            elif isinstance(val, dict):
                lines.append(f"{pad}{key}: {{}}")
            else:
                lines.append(f"{pad}{key}: {_scalar(val)}")
        return lines
    if isinstance(value, list):
        lines = []
        for item in value:
            if isinstance(item, dict):
                body = _dump(item, indent + 1)
                lines.append(f"{pad}- {body[0].lstrip()}")
                lines.extend(body[1:])
            else:
                lines.append(f"{pad}- {_scalar(item)}")
        return lines
    return [f"{pad}{_scalar(value)}"]


def dump_yaml(data: Any) -> str:
    return "\n".join(_dump(data)) + "\n"


def load_yaml(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8")
    try:
        import yaml  # type: ignore

        loaded = yaml.safe_load(text)
        return list(loaded or [])
    except ImportError:
        return _parse_simple(text)


def _parse_simple(text: str) -> list[dict[str, Any]]:
    """Fallback parser for the flat-ish mapping lists this agent writes."""
    items: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    key: str | None = None
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        stripped = raw.strip()
        if stripped.startswith("- "):
            current = {}
            items.append(current)
            stripped = stripped[2:]
            if ":" in stripped:
                key, _, val = stripped.partition(":")
                current[key.strip()] = _coerce(val.strip())
            continue
        if ":" in stripped and current is not None:
            key