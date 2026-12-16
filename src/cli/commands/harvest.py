```python
"""agent/cli/harvest.py — knowledge harvesting from the task trace log.

Adds the `harvest` CLI command:

    agent harvest --window 7d --min-occurrences 3

Scans the task trace log for successful runs, clusters them by
(task_type, tool_sequence, prompt_shape), and emits candidate knowledge
entries as JSON:

    {pattern, preconditions, winning_strategy, avg_latency, avg_tokens,
     occurrences, confidence}

Candidates are appended to `knowledge/candidates.jsonl` and a diff-style
summary is printed to stdout.

    --apply            promote entries with confidence >= 0.8 into the live
                       knowledge base
    --reject <id>      record a negative decision in
                       knowledge/rejections.jsonl so the same candidate is
                       not re-proposed
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import statistics
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

TRACE_LOG = Path(os.environ.get("AGENT_TRACE_LOG", "logs/trace.jsonl"))
KNOWLEDGE_DIR = Path(os.environ.get("AGENT_KNOWLEDGE_DIR", "knowledge"))
CANDIDATES_FILE = KNOWLEDGE_DIR / "candidates.jsonl"
REJECTIONS_FILE = KNOWLEDGE_DIR / "rejections.jsonl"
LIVE_KB_FILE = KNOWLEDGE_DIR / "knowledge.jsonl"

CONFIDENCE_THRESHOLD = 0.8

_WINDOW_RE = re.compile(r"^\s*(\d+)\s*([smhdw])\s*$", re.IGNORECASE)
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


# --------------------------------------------------------------------------
# window parsing
# --------------------------------------------------------------------------
def parse_window(spec: str) -> timedelta:
    """Parse a duration spec such as `7d`, `12h`, `30m`, `90s`, `2w`."""
    m = _WINDOW_RE.match(spec)
    if not m:
        raise argparse.ArgumentTypeError(
            f"invalid window {spec!r}; expected <n><s|m|h|d|w> (e.g. 7d)"
        )
    return timedelta(seconds=int(m.group(1)) * _UNIT_SECONDS[m.group(2).lower()])


# --------------------------------------------------------------------------
# trace records
# --------------------------------------------------------------------------
@dataclass
class TraceRun:
    task_type: str
    tool_sequence: Tuple[str, ...]
    prompt_shape: str
    strategy: str
    latency: float
    tokens: int
    success: bool
    ts: datetime
    preconditions: Dict[str, Any] = field(default_factory=dict)

    @property
    def key(self) -> Tuple[str, Tuple[str, ...], str]:
        return (self.task_type, self.tool_sequence, self.prompt_shape)


def _parse_ts(value: Any) -> datetime:
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=timezone.utc)
    dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _prompt_shape(prompt: str) -> str:
    """Coarse shape of a prompt: token count bucket + normalized skeleton."""
    words = re.findall(r"[A-Za-z_]+|\d+|[^\sA-Za-z0-9]", prompt or "")
    skeleton = " ".join(
        "<N>" if w.isdigit() else "<ID>" if w.startswith("_") else w.lower()
        for w in words[:24]
    )
    bucket = "short" if len(words) < 20 else "mid" if len(words) < 120 else "long"
    return f"{bucket}:{hashlib.sha1(skeleton.encode()).hexdigest()[:10]}"


def iter_runs(path: Path) -> Iterator[TraceRun]:
    if not path.exists():
        return
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            yield TraceRun(
                task_type=rec.get("task_type", "unknown"),
                tool_sequence=tuple(rec.get("tools", []) or ()),
                prompt_shape=_prompt_shape(rec.get("prompt", "")),
                strategy=rec.get("strategy", "default"),
                latency=float(rec.get("latency_ms", 0.0)) / 1000.0,
                tokens=int(rec.get("tokens", 0)),
                success=bool(rec.get("success", False)),
                ts=_parse_ts(rec.get("ts", rec.get("timestamp", 0))),
                preconditions=rec.get("preconditions", {}) or {},
            )


# --------------------------------------------------------------------------
# clustering / candidate construction
# --------------------------------------------------------------------------
@dataclass
class Candidate:
    id: str
    pattern: str
    preconditions: Dict[str, Any]
    winning_strategy: str
    avg_latency: float
    avg_tokens: float
    occurrences: int
    confidence: float

    def to_json(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "pattern": self.pattern,
            "preconditions": self.preconditions,
            "winning_strategy": self.winning_strategy,
            "avg_latency": round(self.avg_latency, 4),
            "avg_tokens": round(self.avg_tokens, 2),
            "occurrences": self.occurrences,
            "confidence": round(self.confidence, 4),
        }


def _confidence(occurrences: int, success_rate: float, latency_stability: float) -> float:
    vol = min(1.0, occurrences / 10.0)
    return round(max(0.0, min(1.0, 0.5 * success_rate + 0.3 * vol + 0.2 * latency_stability)), 4)


def cluster(runs: Sequence[TraceRun], min_occurrences: int) -> List[Candidate]:
    groups: Dict[Tuple[str, Tuple[str, ...], str], List[TraceRun]] = defaultdict(list)
    for r in runs:
        groups[r.key].append(r)

    out: List[Candidate] = []
    for (task_type, tools, shape), grp in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        ok = [r for r in grp if r.success]
        if len(ok) < min_occurrences:
            continue
        lat = [r.latency for r in ok]
        toks = [r.tokens for r in ok]
        mean_lat = statistics.fmean(lat)
        stdev = statistics.pstdev(lat) if len(lat) > 1 else 0.0
        stability = 1.0 - min(1.0, stdev / mean_lat) if mean_lat else 0.0
        strategies = defaultdict(int)
        for r in ok:
            strategies[r.strategy] += 1
        winner = max(strategies.items(), key=lambda kv: kv[1])[0]
        cid = hashlib.sha1(
            f"{task_type}|{'->'.join(tools)}|{shape}".encode()
        ).hexdigest()[:12]
        out.append(
            Candidate(
                id=cid,
                pattern=f"{task_type}[{'->'.join(tools) or 'no-tools'}]({shape})",
                preconditions={
                    "task_type": task_type,
                    "tool_sequence": list(tools),
                    "prompt_shape": shape,
                },
                winning_strategy=winner,
                avg_latency=mean_lat,
                avg_tokens=statistics.fmean(toks),
                occurrences=len(ok),
                confidence=_confidence(len(ok), len(ok) / len(grp), stability),
            )
        )
    return out


# --------------------------------------------------------------------------
# persistence helpers
# --------------------------------------------------------------------------
def _read_jsonl(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():