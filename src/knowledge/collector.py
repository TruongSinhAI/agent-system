"""Automatic post-task capture for the knowledge base.

Every completed task is funnelled through :func:`on_task_complete`, which
normalises the task payload and appends **exactly one** capture record to
``knowledge/entries.jsonl``.  No manual curation is required: the knowledge
base grows from zero entries purely as a side effect of the task lifecycle.

Record schema
-------------
``task_id``, ``timestamp``, ``intent_class``, ``tool_sequence``,
``args_hash``, ``duration_ms``, ``token_cost``, ``retry_count``,
``output_shape``.

The JSONL file is the append-only source of truth.  A SQLite index
(``data/knowledge/index.sqlite``) with an FTS5 table over ``intent_class``
and ``tool_sequence`` is rebuilt nightly (and on demand via
:py:meth:`Collector.rebuild_index`) so that lookups are cheap.

Interestingness gate
--------------------
Not every task deserves a record.  :func:`interestingness` scores a candidate
capture and only records it when the score clears
:data:`INTERESTINGNESS_THRESHOLD`.  A candidate is interesting when any of:

* its ``tool_sequence`` has never been seen before (novel sequence),
* its ``duration_ms`` exceeds the p95 of recently recorded durations,
* its ``intent_class`` has been observed fewer than
  :data:`INTENT_SEEN_THRESHOLD` times.

This keeps the KB from filling with near-duplicates of routine work while
still capturing novel, slow, or rare-intent tasks.

Nightly compaction
------------------
:func:`compact` clusters recorded entries by ``(intent_class, tool_sequence)``
and promotes every cluster with at least :data:`COMPACTION_MIN_OCCURRENCES`
occurrences into the curated ``knowledge/entries.yaml`` file, each cluster
emitted as a canonical ``proven recipe`` block (intent, tool order, argument
hashes, median duration/token cost, retry budget, output shape, occurrence
count, first/last seen).  Compaction is idempotent: re-running it rewrites
the curated file from the full JSONL history.

Wiring
------
Register the hook once, at executor construction time::

    from src.core.executor import Executor
    from src.core.knowledge import install

    install(Executor)          # or install(executor_instance)

``install`` attaches :func:`on_task_complete` to the executor's completion
callbacks (``on_task_complete`` / ``on_complete`` / ``_fire_complete``) and
to the ``TaskResult`` post-processing path, so every finished task lands in
the knowledge base without further plumbing.  :func:`install` also schedules
the nightly compaction job via :class:`NightlyCompactor`.

Public API
----------
``Collector.record(task)``            -> append one capture record (gated)
``Collector.top(intent_class, k=3)``  -> most recent / cheapest entries
``Collector.search(query, k=20)``     -> FTS5 lookup over the nightly index
``Collector.rebuild_index()``         -> rebuild ``index.sqlite``
``interestingness(candidate, stats)`` -> heuristic gate score
``compact(entries, out_path)``        -> promote clusters to ``entries.yaml``
``NightlyCompactor.run()``            -> nightly compaction entry point
``on_task_complete(task)``            -> lifecycle hook (thin wrapper)
``install(target)``                   -> wire the hook + compactor into an executor
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
from contextlib import closing
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

KNOWLEDGE_DIR = Path(os.environ.get("KNOWLEDGE_DIR", "knowledge"))
ENTRIES_JSONL = KNOWLEDGE_DIR / "entries.jsonl"
ENTRIES_YAML = KNOWLEDGE_DIR / "entries.yaml"
INDEX_SQLITE = KNOWLEDGE_DIR / "index.sqlite"

#: A candidate is recorded only when its score is >= this value.
INTERESTINGNESS_THRESHOLD = 1.0
#: An intent_class is "rare" while it has been seen fewer than this many times.
INTENT_SEEN_THRESHOLD = 3
#: Quantile of the recorded-duration distribution used as the "slow" bar.
P95_QUANTILE = 0.95
#: Window of recent durations used to estimate the p95 bar.
P95_WINDOW = 512
#: Clusters with at least this many occurrences become proven recipes.
COMPACTION_MIN_OCCURRENCES = 5
#: Interval between compaction runs.
COMPACTION_INTERVAL = timedelta(hours=24)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(ts: datetime) -> str:
    return ts.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _args_hash(args: Mapping[str, Any] | None) -> str:
    """Stable short hash of a tool argument mapping."""
    try:
        blob = json.dumps(dict(args or {}), sort_keys=True, default=repr)
    except Exception:  # pragma: no cover - defensive
        blob = repr(args)
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()[:16]


def _output_shape(result: Any) -> str:
    """Coarse structural description of a task result."""
    if result is None:
        return "none"
    if isinstance(result, (list, tuple, set)):
        inner = _output_shape(next(iter(result), None)) if result else "empty"
        return f"list[{inner}]"
    if isinstance(result, dict):
        return "dict{" + ",".join(sorted(map(str, result.keys()))[:6]) + "}"
    if isinstance(result, str):
        return f"str:{len(result)}"
    if isinstance(result, (int, float)):
        return "num"
    if isinstance(result, bool):
        return "bool"
    return type(result).__name__


@dataclass
class CaptureRecord:
    """One append-only knowledge-base entry."""

    task_id: str
    timestamp: str