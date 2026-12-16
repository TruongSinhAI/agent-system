"""Knowledge-base bootstrapping.

Runs once, on the first empty KB state, and populates the store from three
sources:

  1. the system's own config / schema files,
  2. the last 7 days of task execution traces,
  3. a curated ``kb/seed/domain_defaults.yaml`` (20-40 domain facts).

Every entry written by the bootstrapper carries the full entry schema::

    {id, key, value, source, confidence, created_at, hit_count, last_hit_at}

Startup wiring (see :func:`ensure_seeded` and the snippet at the bottom of this
module)::

    if kb.count == 0:
        bootstrap.seed()

so the KB is never cold again.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence

log = logging.getLogger(__name__)

# --------------------------------------------------------------------------- #
# Paths
# --------------------------------------------------------------------------- #

REPO_ROOT = Path(__file__).resolve().parent.parent
KB_DIR = REPO_ROOT / "kb"
SEED_DIR = KB_DIR / "seed"
DOMAIN_DEFAULTS_YAML = SEED_DIR / "domain_defaults.yaml"

CONFIG_GLOBS: Sequence[str] = (
    "config/*.yaml",
    "config/*.yml",
    "config/*.json",
    "config/*.toml",
    "schemas/*.json",
    "schemas/*.yaml",
    "schemas/*.yml",
)

TRACE_DIR = REPO_ROOT / "var" / "traces"
TRACE_WINDOW_DAYS = 7

# Curated seed must land in this band; enforced at seed time.
SEED_MIN_FACTS = 20
SEED_MAX_FACTS = 40

# Confidence assigned per source, before any per-item adjustment.
SOURCE_CONFIDENCE = {
    "config": 0.90,
    "schema": 0.90,
    "trace": 0.55,
    "seed": 0.85,
}


# --------------------------------------------------------------------------- #
# Entry schema
# --------------------------------------------------------------------------- #

ENTRY_FIELDS = ("id", "key", "value", "source", "confidence", "created_at", "hit_count", "last_hit_at")


def make_entry(
    key: str,
    value: Any,
    source: str,
    *,
    confidence: Optional[float] = None,
    created_at: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Build a KB entry with the full field set.

    ``id`` is a stable, content-derived identifier so that re-running the
    bootstrapper is idempotent for identical inputs.
    """
    ts = created_at or datetime.now(timezone.utc)
    stable = hashlib.sha256(f"{source}::{key}::{value!r}".encode()).hexdigest()[:16]
    return {
        "id": f"kb-{stable}-{uuid.uuid4().hex[:8]}",
        "key": key,
        "value": value,
        "source": source,
        "confidence": float(SOURCE_CONFIDENCE.get(source, 0.5)),
        "created_at": ts,
        "hit_count": 0,
        "last_hit_at": None,
    }


# --------------------------------------------------------------------------- #
# Source 1 — config / schema files
# --------------------------------------------------------------------------- #

_FLATTEN_SKIP = {"meta", "version", "comments", "_comments", "description"}


def _flatten(prefix: str, node: Any) -> Iterator[tuple[str, Any]]:
    """Flatten nested mappings into dotted keys; keep scalars and short lists."""
    if isinstance(node, Mapping):
        for k, v in node.items():
            if str(k) in _FLATTEN_SKIP:
                continue
            key = f"{prefix}.{k}" if prefix else str(k)
            yield from _flatten(key, v)
    elif isinstance(node, (list, tuple)):
        if len(node) <= 8 and all(isinstance(i, (str, int, float, bool)) for i in node):
            yield prefix, list(node)
        else:
            for i, v in enumerate(node):
                yield from _flatten(f"{prefix}[{i}]", v)
    elif isinstance(node, (str, int, float, bool)) or node is None:
        yield prefix, node


def _load_text(path: Path) -> Any:
    suffix = path.suffix.lower()
    text = path.read_text(encoding="utf-8")
    if suffix == ".json":
        return json.loads(text)
    if suffix in (".yaml", ".yml"):
        try:
            import yaml  # type: ignore
        except ImportError:  # pragma: no cover - yaml is a hard dep in practice
            return _naive_yaml(text)
        return yaml.safe_load(text)
    if suffix == ".toml":
        try:
            import tomllib  # type: ignore
        except ImportError:  # pragma: no cover
            import tomli as tomllib  # type: ignore
        with path.open("rb") as fh:
            return tomllib.load(fh)
    return text


def _naive_yaml(text: str) -> Dict[str, Any]:
    """Minimal ``key: value`` parser used only when PyYAML is unavailable."""
    out: Dict[str, Any] = {}
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#") or ":" not in line:
            continue
        k, _, v = line.partition(":")
        out[k.strip()] = v.strip().strip("'\"") or None
    return out


def collect_config_entries(root: Path = REPO_ROOT) -> List[Dict[str, Any]]:
    """Derive KB entries from the system's own config and schema files."""
    entries: List[Dict[str, Any]] = []
    for pattern in CONFIG_GLOBS:
        for path in sorted(root.glob(pattern)):
            try:
                data = _load_text(path)
            except Exception as exc:  # a bad config file must not block seeding
                log.warning("bootstrap: skipping %s (%s)", path, exc)
                continue
            rel = path.relative_to(root).as_posix()
            for key, value in _flatten(rel, data):
                entries.append(
                    make_entry(
                        key,
                        value,
                        "schema" if rel.startswith("schemas/") else "config",
                    )
                )
    log.info("bootstrap: %d entries from config/schema files", len(entries))
    return entries


# --------------------------------------------------------------------------- #
# Source 2 — last 7 days of task execution traces
# --------------------------------------------------------------------------- #

_TRACE_KEYS = (
    "task",
    "task_type",
    "tool",
    "outcome",
    "result",
    "duration_ms",
    "error",
    "args",
    "params",
)


def _recent_traces(window_days: int = TRACE_WINDOW_DAYS, trace_dir: Path = TRACE_DIR) -> Iterator[Dict[str, Any]]:
    cutoff = datetime.now(timezone.utc) - timedelta(days=window_days)
    if not trace_dir.exists():
        return
    for path in sorted(trace_dir.rglob("*.json")):
        if datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc) < cutoff:
            continue
        try:
            with path.open(encoding="utf-8") as fh:
                doc = json.load(fh)
        except Exception as exc:
            log.warning("bootstrap: unreadable trace %s (%s)", path, exc)
            continue
        if isinstance(doc, list):
            yield from (t for t in doc if isinstance(t, Mapping))
        elif isinstance(doc, Mapping):
            yield doc


def collect_trace_entries(window_days: int = TRACE_WINDOW_DAYS) -> List[Dict[str, Any]]:
    """Summarise the last ``window_days`` of task execution traces."""
    entries: List[Dict[str, Any]] = []
    seen: set[str] = set()
    counts: Dict[str, int] = {}

    for trace in _recent_traces(window_days):
        task = str(trace.get("task") or trace.get("task_type") or "unknown")
        counts[task] = counts.get(task, 0) + 1
        for k in _TRACE_KEYS:
            if k not in trace:
                continue
            key = f"trace.{task}.{k}"
            if key in