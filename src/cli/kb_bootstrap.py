#!/usr/bin/env python3
"""kb-bootstrap -- seed the knowledge base by mining the historical task execution log.

Registered as the ``kb-bootstrap`` CLI command::

    kb-bootstrap [--dry-run] [--min-occurrences N] [--from-failures] [...]

What it does
------------
1. Reads the existing execution log (447 recorded tasks by default; the file
   may grow) and clusters *successful* task traces by
   ``(task_type, tool_sequence, input_signature)``.
2. For every cluster with ``>= --min-occurrences`` (default 5) occurrences, the
   highest-scoring trace is promoted to a canonical **playbook** entry carrying
   the trigger pattern, the ordered steps, the tools used and the observed
   duration.
3. Entries are written to ``knowledge/playbooks/*.json`` using the schema::

       {
         "id": "pb-<slug>-<hash>",
         "trigger": {...},
         "steps": [...],
         "tools": [...],
         "avg_duration_ms": 0,
         "success_count": 0,
         "sample_task_ids": [...],
         "created_from": "auto-mined",
         "confidence": "low|medium|high"
       }

4. ``--from-failures`` flips the same pipeline onto failed tasks and emits
   **anti-pattern** entries (same schema, ``knowledge/anti_patterns/*.json``)
   once failures exist in the log.
5. ``--dry-run`` previews the entries on stdout without touching the filesystem.

``kb`` subcommand group
-----------------------
The same mining pipeline is exposed through the ``kb`` command group that is
registered in ``src/cli/main.py``::

    kb bootstrap [--days N] [--limit N] [--min-cluster N] [--dry-run]
    kb stats [--days N] [--top N]

``kb bootstrap`` scans the task logs for the last ``--days`` days (bounded to
``--limit`` tasks), clusters them by ``(task_type, tool_chain)`` using a short
signature hash and, for every cluster with ``n >= 3`` members, emits a KB entry
holding the most common successful prompt template, the median duration and the
median token cost.  ``kb stats`` prints the entry count, the growth rate and
the top clusters that are not yet represented in the knowledge base.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

DEFAULT_LOG_PATHS = (
    "logs/executions.jsonl",
    "logs/execution_log.jsonl",
    "logs/tasks.jsonl",
    "knowledge/../logs/executions.json",
    "executions.jsonl",
)
DEFAULT_KB_DIR = "knowledge"
DEFAULT_MIN_OCCURRENCES = 5
DEFAULT_MAX_SAMPLES = 10
SUCCESS_STATES = {"success", "succeeded", "ok

# --- kb bootstrap / kb stats ---------------------------------------------

MIN_CLUSTER_SIZE = 3
DEFAULT_BOOTSTRAP_DAYS = 30
DEFAULT_BOOTSTRAP_LIMIT = 500
DEFAULT_STATS_TOP = 5

ClusterKey = Tuple[str, Tuple[str, ...]]


def cluster_signature(task_type: str, tool_chain: Sequence[str]) -> str:
    """Short, stable hash of a ``(task_type, tool_chain)`` cluster key."""
    payload = "\x1f".join([task_type, *tool_chain])
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:12]


def cluster_key(task: Dict[str, Any]) -> ClusterKey:
    task_type = str(task.get("task_type") or task.get("type") or "unknown")
    chain = task.get("tool_chain") or task.get("tools") or task.get("tool_sequence") or []
    if isinstance(chain, str):
        chain = [part for part in re.split(r"[>,\s]+", chain) if part]
    return (task_type, tuple(str(step) for step in chain))


def median(values: Sequence[float]) -> float:
    ordered = sorted(float(v) for v in values if v is not None)
    if not ordered:
        return 0.0
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def most_common_template(traces: Iterable[Dict[str, Any]]) -> str:
    counter: Dict[str, int] = defaultdict(int)
    for trace in traces:
        template = trace.get("prompt_template") or trace.get("input_signature") or ""
        if template:
            counter[str(template)] += 1
    if not counter:
        return ""
    return max(counter.items(), key=lambda kv: kv[1])[0]


def load_tasks(paths: Sequence[str] = DEFAULT_LOG_PATHS, limit: int = DEFAULT_BOOTSTRAP_LIMIT) -> List[Dict[str, Any]]:
    tasks: List[Dict[str, Any]] = []
    for path in paths:
        if not os.path.exists(path):
            continue
        with open(path, "r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    tasks.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        if len(tasks) >= limit:
