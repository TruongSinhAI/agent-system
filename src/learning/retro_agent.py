"""Nightly retrospective agent.

Runs after the daily batch and distils the day's task log into durable,
deduplicated lessons stored in ``knowledge/base.md``.

Pipeline
--------
1. Load the day's task log (JSONL, one task per line).
2. Cluster tasks by ``(template, tool, agent)``.
3. Per cluster compute: volume, latency p50/p95, retry count, token cost.
4. Distil each qualifying cluster into a lesson entry::

       {id, scope: 'task_type', trigger, lesson, evidence: [task_ids],
        confidence, created_at, hits}

5. Append only *new* entries to the KB.  Idempotency is guaranteed by a
   ``scope + trigger`` hash: an entry that already exists is never re-created,
   it only gets its ``hits`` counter bumped.  At most
   ``MAX_NEW_ENTRIES_PER_NIGHT`` (20) entries are added per night so the KB
   grows gradually instead of exploding.

Usage
-----
    python -m src.learning.retro_agent --date today --dry-run
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------

DEFAULT_TASK_LOG = Path("logs/tasks.jsonl")
DEFAULT_KB_PATH = Path("knowledge/base.md")

SCOPE = "task_type"
MAX_NEW_ENTRIES_PER_NIGHT = 20
MIN_CLUSTER_SIZE = 5

# USD per 1k tokens, used only to rank clusters by economic weight.
PRICE_PER_1K_TOKENS = 0.002

KB_HEADER = "# Knowledge base\n"
ENTRY_SEP = "\n## "


# --------------------------------------------------------------------------
# model
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Task:
    id: str
    ts: str
    template: str
    tool: str
    agent: str
    latency_ms: float
    retries: int
    tokens: int
    status: str = "ok"

    @classmethod
    def parse(cls, raw: dict) -> "Task":
        return cls(
            id=str(raw.get("id") or raw.get("task_id") or ""),
            ts=str(raw.get("ts") or raw.get("created_at") or ""),
            template=str(raw.get("template") or "unknown"),
            tool=str(raw.get("tool") or "unknown"),
            agent=str(raw.get("agent") or "unknown"),
            latency_ms=float(raw.get("latency_ms") or 0.0),
            retries=int(raw.get("retries") or 0),
            tokens=int(raw.get("tokens") or raw.get("total_tokens") or 0),
            status=str(raw.get("status") or "ok"),
        )


@dataclass
class Cluster:
    template: str
    tool: str
    agent: str
    volume: int = 0
    latencies: List[float] = field(default_factory=list)
    retries: int = 0
    tokens: int = 0
    failures: int = 0
    evidence: List[str] = field(default_factory=list)

    @property
    def key(self) -> Tuple[str, str, str]:
        return (self.template, self.tool, self.agent)

    def add(self, task: Task) -> None:
        self.volume += 1
        self.latencies.append(task.latency_ms)
        self.retries += task.retries
        self.tokens += task.tokens
        if task.status not in ("ok", "success"):
            self.failures += 1
        if task.id:
            self.evidence.append(task.id)

    # -- metrics -----------------------------------------------------------
    def p50(self) -> float:
        return _percentile(self.latencies, 50)

    def p95(self) -> float:
        return _percentile(self.latencies, 95)

    def retry_rate(self) -> float:
        return self.retries / self.volume if self.volume else 0.0

    def failure_rate(self) -> float:
        return self.failures / self.volume if self.volume else 0.0

    def token_cost(self) -> float:
        return self.tokens / 1000.0 * PRICE