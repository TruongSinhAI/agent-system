Reusable-macro proposals.

A scheduled background agent runs weekly over the knowledge base and the last
30 days of traces. It clusters recurring intents, and for any cluster with
``seen_count >= 5`` and near-identical tool-call sequences, it generates a
candidate reusable macro: a named function with parameterized arguments plus a
docstring. Candidates are written to ``proposals/macros.jsonl`` with a
``promote`` flag. A human approves them into ``src/macros/`` via the CLI::

    macro list
    macro show <name>
    macro promote <name>

A second background agent, ``PatternAgent``, runs nightly over the day's task
logs. It clusters them by tool-chain signature, flags any chain occurring more
than ``MIN_CHAIN_OCCURRENCES`` times as a ``candidate_automation``, and drafts a
reusable workflow spec (steps, args, verification assertion) for each one into
``proposals/automation_queue.json``. Specs are applied and registered as task
types through::

    agent propose --list
    agent propose --apply <id>

Every run logs its proposed/applied counts so the agent's own adoption rate is
trackable in ``proposals/automation_adoption.jsonl``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import textwrap
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Iterator, Sequence

PROPOSALS_PATH = Path("proposals/macros.jsonl")
MACROS_DIR = Path("src/macros")
TRACE_WINDOW_DAYS = 30
MIN_CLUSTER_SEEN = 5
SEQUENCE_SIMILARITY_THRESHOLD = 0.9

AUTOMATION_QUEUE_PATH = Path("proposals/automation_queue.json")
ADOPTION_LOG_PATH = Path("proposals/automation_adoption.jsonl")
TASK_TYPES_DIR = Path("src/tasks")
NIGHTLY_WINDOW_HOURS = 24
MIN_CHAIN_OCCURRENCES = 20


# --------------------------------------------------------------------------- #
# Trace / KB reading
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class Trace:
    trace_id: str
    intent: str
    tool_calls: tuple[str, ...]
    args: dict[str, str]
    ts: datetime


def read_traces(window_days: int = TRACE_WINDOW_DAYS, now: datetime | None = None) -> list[Trace]:
    """Return traces from the last ``window_days`` days."""
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=window_days)
    traces: list[Trace] = []
    for line in _iter_jsonl(Path("traces")):
        ts = datetime.fromtimestamp(line["ts"], tz=timezone.utc)
        if ts < cutoff:
            continue
        traces.append(
            Trace(
                trace_id=line["trace_id"],
                intent=line["intent"],
                tool_calls=tuple(line["tool_calls"]),
                args=dict(line.get("args", {})),
                ts=ts,
            )
        )
    return traces


def read_day_traces(now: datetime | None = None) -> list[Trace]:
    """Return traces from the last ``NIGHTLY_WINDOW_HOURS`` hours."""
    return read_traces(window_days=NIGHTLY_WINDOW_HOURS // 24, now=now)


def read_kb_intents() -> set[str]:
    """Return intents documented in the knowledge base."""
    intents: set[str] = set()
    for path in sorted(Path("kb").glob("*.md")):
        for match in re.finditer(r"^intent:\s*(\S+)\s*$", path.read_text(), re.MULTILINE):
            intents.add(match.group(1))
    return intents


def _iter_jsonl(directory: Path) -> Iterator[dict]:
    if not directory.is_dir():
        return
    for path in sorted(directory.glob("*.jsonl")):
        with path.open() as fh:
            for line in fh:
                line = line.strip()
                if line:
                    yield json.loads(line)


# --------------------------------------------------------------------------- #
# Clustering
# --------------------------------------------------------------------------- #

@dataclass
class IntentCluster:
    intent: str
    seen_count: int = 0
    sequences: list[tuple[str, ...]] = field(default_factory=list)
    arg_slots: dict[str, list[str]] = field(default_factory=list)
    trace_ids: list[str] = field(default_factory=list)

    def add(self, trace: Trace) -> None:
        self.seen_count += 1
        self