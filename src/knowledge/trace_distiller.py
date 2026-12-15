```python
"""Automatic trace-to-knowledge distillation pipeline.

Every completed task emits a structured trace record to
``.traces/YYYY-MM-DD/<task_id>.json``::

    {
      "task_signature": "<normalized prompt hash>:<tool sequence>",
      "tools_used": ["read_file", "edit_file"],
      "latency_ms": 1834,
      "token_cost": 5120,
      "output_hash": "sha256:...",
      "self_score": 0.82
    }

A nightly job clusters those traces by ``task_signature`` and promotes any
signature seen ``>= --min-occurrences`` times *with a consistent tool
sequence* into a candidate KB entry::

    {
      "id": "kb-<signature prefix>",
      "signature": "...",
      "canonical_tool_sequence": ["read_file", "edit_file"],
      "avg_latency": 1712.4,
      "avg_tokens": 4980.2,
      "last_seen": "2024-05-11T02:00:00Z",
      "hit_count": 7
    }

Candidates are appended to ``knowledge/inbox.jsonl`` for review; accepted
entries are moved to ``knowledge/entries.jsonl``.

Nightly invocation::

    python -m src.knowledge.trace_distiller --min-occurrences 3

CLI invocation::

    kb distill --since 7d --min-occurrences 3 --dry-run
"""

from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import os
import re
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Paths
# --------------------------------------------------------------------------- #

TRACES_DIR = Path(os.environ.get("TRACES_DIR", ".traces"))
KNOWLEDGE_DIR = Path(os.environ.get("KNOWLEDGE_DIR", "knowledge"))
INBOX_PATH = KNOWLEDGE_DIR / "inbox.jsonl"
ENTRIES_PATH = KNOWLEDGE_DIR / "entries.jsonl"

SCHEMA_VERSION = 1
_SINCE_RE = re.compile(r"^(\d+)\s*([smhdw])$", re.IGNORECASE)
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _utcnow() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc)


def _iso(ts: _dt.datetime) -> str:
    return ts.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _sha256(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def normalize_prompt(prompt: str) -> str:
    """Normalize a prompt before hashing.

    Lowercases, collapses whitespace, strips trailing punctuation and masks
    opaque identifiers (uuids, hex blobs, paths, numbers) so that semantically
    identical tasks collapse onto one signature.
    """
    text = prompt.strip().lower()
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"[\"'`]+", "", text)
    text = re.sub(r"\b[0-9a-f]{8,}\b", "<id>", text)
    text = re.sub(
        r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
        "<uuid>",
        text,
    )
    text = re.sub(r"(?:/[\w.\-]+)+", "<path>", text)
    text = re.sub(r"\b\d+(?:\.\d+)?\b", "<n>", text)
    text = re.sub(r"[.!?,;:]+$", "", text)
    return text


def task_signature(prompt: str, tools: Sequence[str]) -> str:
    """Normalized prompt hash + canonical tool sequence."""
    prompt_hash = hashlib.sha256(normalize_prompt(prompt).encode("utf-8")).hexdigest()[:16]
    tool_seq = ">".join(tools) if tools else "<none>"
    return f"{prompt_hash}:{tool_seq}"


def parse_since(value: str) -> _dt.timedelta:
    """Parse ``7d``, ``36h``, ``30m``, ``90s``, ``2w`` into a timedelta."""
    match = _SINCE_RE.match(value.strip())
    if not match:
        raise argparse.ArgumentTypeError(
            f"invalid --since value {value!r}; expected e.g. 7d, 36h, 30m"
        )
    return _dt.timedelta(seconds=int(match.group(1)) * _UNIT_SECONDS[match.group(2).lower()])


def _read_jsonl(path: Path) -> Iterator[Dict[str, Any]]:
    if not path.exists():
        return
    with path.open("r", encoding="utf-8") as handle:
        for lineno, line in enumerate(handle, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError as exc:  # pragma: no cover - defensive
                print(f"[warn] {path}:{lineno}: skipping malformed line ({exc})", file=sys.stderr)


def _append_jsonl(path: Path, records: Iterable[Dict[str, Any]]) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with path.open("a", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, sort_keys=True, ensure_ascii=False) + "\n")
            count += 1
    return count


# --------------------------------------------------------------------------- #
# Trace writing
# --------------------------------------------------------------------------- #

@dataclass
class TraceRecord:
    task_id: str
    task_signature: str
    tools_used: List[str]
    latency_ms: int
    token_cost: int
    output_hash: str
    self_score: float
    prompt: str = ""
    ts: _dt.datetime = field(default_factory=_utcnow)

    def to_json(self) -> Dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "task_id": self.task_id,
            "ts": _iso(self.ts),
            "task_signature": self.task_signature,
            "tools_used": self.tools_used,
            "latency_ms": self.latency_ms,
            "token_cost": self.token_cost,
            "output_hash": self.output_hash,
            "self_score": self.self_score,
        }


def write_trace(record: TraceRecord, root: Path = TRACES_DIR) -> Path:
    """Write a structured trace record to ``.traces/YYYY-MM-DD/<task_id>.json``."""
    day_dir = root / record.ts.strftime("%Y-%m-%d")
    day_dir.mkdir(parents=True, exist_ok=True)
    path = day_dir / f"{record.task_id}.json"
    tmp = path.with_suffix(".json.tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        json.dump(record.to_json(), handle, indent=2, sort_keys=True)
        handle.write("\n")
    tmp.replace(path)
    return path


def record_trace(
    *,
    task_id: str,
    prompt: str,
    tools_used: Sequence[str],
    latency_ms: int,
    token_cost: int,
