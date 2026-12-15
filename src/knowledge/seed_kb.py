```python
#!/usr/bin/env python3
"""Knowledge-base bootstrapper.

Seeds an empty KB (0 entries) from three sources on first run:

  1. ``config/kb_seed.yaml``  -- curated domain invariants, glossary terms and
     known-good task recipes.
  2. Task traces             -- reverse-engineered entries derived from the
     last 7 days of *successful* traces (task_type -> winning
     prompt / params / tool sequence).
  3. Static project metadata -- repo layout, API schemas, env vars.

Every entry uses the schema::

    {id, kind, task_type, content, source_trace_id, confidence,
     created_at, hits, last_hit_at}

CLI::

    kb seed --dry-run     # show what would be written, touch nothing
    kb seed --apply       # write the entries to the KB store
    kb stats              # print entry counts by kind
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

KB_PATH = Path(os.environ.get("KB_PATH", ".kb/entries.jsonl"))
SEED_YAML = Path(os.environ.get("KB_SEED_YAML", "config/kb_seed.yaml"))
TRACE_DIR = Path(os.environ.get("KB_TRACE_DIR", ".traces"))
REPO_ROOT = Path(os.environ.get("KB_REPO_ROOT", "."))
TRACE_WINDOW_DAYS = int(os.environ.get("KB_TRACE_WINDOW_DAYS", "7"))

KINDS = ("invariant", "glossary", "recipe", "trace_pattern", "repo_layout",
         "api_schema", "env_var")

# --------------------------------------------------------------------------
# Schema
# --------------------------------------------------------------------------


@dataclass
class Entry:
    id: str
    kind: str
    task_type: str
    content: Dict[str, Any]
    source_trace_id: Optional[str] = None
    confidence: float = 0.5
    created_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat())
    hits: int = 0
    last_hit_at: Optional[str] = None

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True)


def make_id(kind: str, task_type: str, content: Dict[str, Any]) -> str:
    """Deterministic id so re-seeding is idempotent."""
    payload = json.dumps({"k": kind, "t": task_type, "c": content},
                         sort_keys=True, default=str)
    return f"{kind[:4]}-{hashlib.sha1(payload.encode()).hexdigest()[:12]}"


# --------------------------------------------------------------------------
# Store
# --------------------------------------------------------------------------


def load_entries(path: Path = KB_PATH) -> List[Entry]:
    if not path.exists():
        return []
    out: List[Entry] = []
    with path.open() as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            out.append(Entry(**json.loads(line)))
    return out


def save_entries(entries: Iterable[Entry], path: Path = KB_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with tmp.open("w") as fh:
        for e in entries:
            fh.write(e.to_json() + "\n")
    tmp.replace(path)


def merge(existing: List[Entry], new: Iterable[Entry]) -> List[Entry]:
    by_id = {e.id: e for e in existing}
    for e in new:
        if e.id not in by_id:
            by_id[e.id] = e
    return sorted(by_id.values(), key=lambda e: e.id)


# --------------------------------------------------------------------------
# Source 1: curated seed file
# --------------------------------------------------------------------------


def _load_yaml(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    try:
        import yaml  # type: ignore
        return yaml.safe_load(path.read_text()) or {}
    except ImportError:
        # Minimal fallback: the seed file is a flat, indentation-only subset.
        return _tiny_yaml(path.read_text())


def _tiny_yaml(text: str) -> Dict[str, Any]:
    root: Dict[str, Any] = {}
    stack: List[tuple[int, Any]] = [(-1, root)]
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip())
        key, _, val = raw.strip().partition(":")
        val = val.strip()
        while stack and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]
        if val:
            parent[key] = val
        else:
            child: Dict[str, Any] = {}
            parent[key] = child
            stack.append((indent, child))
    return root


def seed_from_curated(path: Path = SEED_YAML) -> Iterator[Entry]:
    doc = _load_yaml(path)
    for kind in ("invariants", "glossary", "recipes"):
        for item in doc.get(kind) or []:
            if isinstance(item, str):
                item = {"term": item} if kind == "glossary" else {"text": item}
            yield Entry(
                id=make_id(kind.rstrip("s"), item.get("task_type", "general"), item),
                kind=kind.rstrip("s"),
                task_type=item.get("task_type", "general"),
                content=item,
                confidence=float(item.get("confidence", 0.95)),
            )


# --------------------------------------------------------------------------
# Source 2: last 7 days of successful traces
# --------------------------------------------------------------------------


def _recent_traces(window_days: int = TRACE_WINDOW_DAYS,
                   trace_dir: Path = TRACE_DIR) -> Iterator[Dict[str, Any]]:
    cutoff = datetime.now(timezone.utc) - timedelta(days=window_days)
    if not trace_dir.exists():
        return
    for p in sorted(trace_dir.glob("*.json")):
        try:
            rec = json.loads(p.read_text())
        except (json.JSONDecodeError, OSError):
            continue
        ts = rec.get("ts") or rec.get("created_at")
        try:
            when = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            continue
        if when >= cutoff and rec.get("status") == "success":
            yield rec


def seed_from_traces(window_days: int = TRACE_WINDOW_DAYS) -> Iterator[Entry]:
    """task_type -> winning prompt / params / tool sequence."""
    winners: Dict[str, Dict[str, Any]] = {}
    for rec in _recent_traces(window_days):
        tt = rec.get("task_type") or "general"
        score = float(rec.get("score", rec.get("reward", 1.0)))
        cur = winners.get(tt)
        if cur is None or score > cur["_score"]:
            winners[tt] = {
                "_score": score,
                "trace_id": rec.get("id") or rec.get("trace_id"),
                "prompt": rec.get("prompt"),
                "params": rec.get("params"),
                "tools": rec.get("tool_sequence") or rec.get("tools"),
            }
    for tt, w in winners.items():
        content = {k: v for k, v in w.items() if k != "_score"}
        yield Entry(
            id=make_id("trace_pattern", tt, content),
            kind="trace_pattern",
            task_type=tt,
            content=content,
            source_trace_id=w["trace_id"],
            confidence=min(0.99, 0.5 + 0.5 * w["_score"]),
        )


# --------------------------------------------------------------------------
# Source 3: static project metadata
# --------------------------------------------------------------------------

SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", ".kb",
             ".mypy_cache", ".pytest_cache", "dist", "build"}


def seed_from_repo_layout(root: Path = REPO_ROOT) -> Iterator[Entry]:
    tree: List[str] = []
    for dirpath, dirnames, filenames in os.walk(root):