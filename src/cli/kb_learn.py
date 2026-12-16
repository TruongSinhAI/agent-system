```python
"""kb learn — mine knowledge/base.jsonl for promotable candidate entries.

Usage:
    kb learn [--since 7d] [--min-cluster 3]
    kb learn --promote <id>

Scans knowledge/base.jsonl, groups tasks by task_signature and by
tool-call sequence, and emits candidate entries to knowledge/candidates.jsonl:

  (a) repeated_pattern   signatures seen >= min_cluster times with a
                         templated solution
  (b) parameter_defaults most common param values per tool
  (c) anti_patterns      any tool-call sequence that ever required a retry

Candidates carry a confidence score and stay out of base.jsonl until
promoted explicitly with `kb learn --promote <id>`.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

BASE_PATH = Path("knowledge/base.jsonl")
CANDIDATES_PATH = Path("knowledge/candidates.jsonl")

CANDIDATE_KINDS = ("repeated_pattern", "parameter_defaults", "anti_patterns")
DEFAULT_MIN_CLUSTER = 3
DEFAULT_SINCE = "7d"

_SINCE_RE = re.compile(r"^\s*(\d+)\s*([smhdw])\s*$", re.IGNORECASE)
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}

# Tokens stripped from a signature so that only the task shape remains.
_SIGNATURE_STRIP = re.compile(r"\b\d+\b|\b[0-9a-f]{8,}\b", re.IGNORECASE)


# --------------------------------------------------------------------------
# time window
# --------------------------------------------------------------------------
def parse_since(value: str) -> timedelta:
    """Parse a duration like '7d', '36h', '30m', '2w', '500s'."""
    match = _SINCE_RE.match(value)
    if not match:
        raise ValueError(f"invalid --since value: {value!r}")
    amount, unit = int(match.group(1)), match.group(2).lower()
    return timedelta(seconds=amount * _UNIT_SECONDS[unit])


def parse_timestamp(raw: Any) -> Optional[datetime]:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


# --------------------------------------------------------------------------
# reading
# --------------------------------------------------------------------------
def iter_records(path: Path, since: Optional[timedelta]) -> Iterator[Dict[str, Any]]:
    cutoff = None if since is None else datetime.now(timezone.utc) - since
    with path.open("r", encoding="utf-8") as handle:
        for lineno, line in enumerate(handle, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError as exc:
                print(f"warn: {path}:{lineno}: skipping malformed line ({exc})",
                      file=sys.stderr)
                continue
            if not isinstance(record, dict):
                continue
            if cutoff is not None:
                ts = parse_timestamp(record.get("timestamp") or record.get("ts"))
                if ts is not None and ts < cutoff:
                    continue
            record["_lineno"] = lineno
            yield record


def tool_calls(record: Dict[str, Any]) -> List[str]:
    calls = record.get("tool_calls") or record.get("tools") or []
    out: List[str] = []
    for call in calls:
        if isinstance(call, str):
            out.append(call)
        elif isinstance(call, dict):
            name = call.get("tool") or call.get("name")
            if name:
                out.append(str(name))
    return out


def required_retry(record: Dict[str, Any]) -> bool:
    if record.get("retried") or record.get("retry"):
        return True
    calls = record.get("tool_calls") or []
    for call in calls:
        if isinstance(call, dict) and call.get("retried"):
            return True
    return False


def signature_of(record: Dict[str, Any]) -> Optional[str]:
    sig = record.get("task_signature")
    if isinstance(sig, str) and sig.strip():
        return sig.strip()
    task = record.get("task") or record.get("prompt")
    if not isinstance(task, str) or not task.strip():
        return None
    normalized = _SIGNATURE_STRIP.sub("#", task.strip().lower())
    normalized = re.sub(r"\s+", " ", normalized)
    return normalized


def params_of(record: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Return {tool: {param: value}} for one record."""
    out: Dict[str, Dict[str, Any]] = {}
    for call in record.get("tool_calls") or []:
        if not isinstance(call, dict):
            continue
        name = call.get("tool") or call.get("name")
        if not name:
            continue
        args = call.get("params") or call.get("args") or {}
        if isinstance(args, dict):
            out.setdefault(str(name), {}).update(args)
    return out


def templated_solution(records: Iterable[Dict[str, Any]]) -> str:
    """Build a solution template from the most common solution text."""
    texts = [r.get("solution") for r in records
             if isinstance(r.get("solution"), str) and r["solution"].strip()]
    if not texts:
        return ""
    counter = Counter(texts)
    best, _ = counter.most_common(1)[0]
    return _SIGNATURE_STRIP.sub("<#>", best.strip())


# --------------------------------------------------------------------------
# candidate construction
# --------------------------------------------------------------------------
def _confidence(count: int, total: int, floor: float = 0.35, cap: float = 0.97) -> float:
    if total <= 0:
        return floor
    ratio = count / total
    return round(min(cap, floor + ratio * (cap - floor)), 3)


def repeated_pattern_candidates(
    by_signature: Dict[str, List[Dict[str, Any]]],
    total: int,
    min_cluster: int,
) -> Iterator[Dict[str, Any]]:
    for sig, records in sorted(by_signature.items()):
        if len(records) < min_cluster:
            continue
        yield {
            "kind": "repeated_pattern",
            "task_signature": sig,
            "count": len(records),
            "solution": templated_solution(records),
            "confidence": _confidence(len(records), total),
            "evidence": [r["_lineno"] for r in records],
        }


def parameter_defaults_candidates(
    by_tool: Dict[str, Dict[str, Counter]],
    total: int,
    min_cluster: int,
) -> Iterator[Dict[str, Any]]:
    for tool in sorted(by_tool):
        per_param = by_tool[tool]
        defaults = {}
        for param, counter in sorted(per_param.items()):
            if not counter:
                continue
            value, count = counter.most_common(1)[0]
            if count < min_cluster:
                continue
            defaults[param] = {
                "value": value,
                "count": count,
                "observed": sum(counter.values()),
            }
        if not defaults:
            continue
        yield {
            "kind": "parameter_defaults",
            "tool": tool,
            "defaults": defaults,
            "confidence": _confidence(
                min(d["count"] for d in defaults.values()), total
            ),
        }


def anti_patterns_candidates(
    by_sequence: Dict[Tuple[str, ...], List[Dict[str, Any]]],
    total: int,
) -> Iterator[Dict[str, Any]]:
    for seq, records in sorted(by_sequence.items(), key=lambda kv: kv[0]):
        retried = [r for r in records if required_retry(r)]
        if not retried:
            continue
        yield {
            "kind": "anti_patterns",
            "sequence": list(seq),
            "count": len