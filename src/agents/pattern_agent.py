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

A third nightly agent, ``pattern_agent``, runs ``kb learn`` first so the
knowledge base reflects the day's traces, then turns every promoted pattern
into a reusable artifact: a prompt fragment for narrative patterns, or a helper
function for mechanical ones. Each artifact is opened as a proposal in
``proposals/`` rather than written straight into the tree, so promotion stays a
human decision. The same run computes a coverage ratio -- tasks matching an
existing KB pattern divided by total tasks -- and appends it to
``metrics/history.jsonl``. Coverage below 40% for three consecutive days raises
an alert::

    pattern agent --run
    pattern coverage --last 7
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

PATTERN_PROPOSALS_PATH = Path("proposals/pattern_fragments.jsonl")
METRICS_HISTORY_PATH = Path("metrics/history.jsonl")
COVERAGE_ALERT_THRESHOLD = 0.40
COVERAGE_ALERT_STREAK = 3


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

# --------------------------------------------------------------------------- #
# pattern_agent: KB learn -> reusable artifacts -> coverage metric
# --------------------------------------------------------------------------- #

@dataclass
class PatternProposal:
    pattern_id: str
    kind: str  # "prompt_fragment" | "helper_function"
    name: str
    body: str
    source_pattern: str
    created: str

    def to_json(self) -> dict:
        return {
            "pattern_id": self.pattern_id,
            "kind": self.kind,
            "name": self.name,
            "body": self.body,
            "source_pattern": self.source_pattern,
            "created": self.created,
            "promote": False,
        }


def run_kb_learn(now: datetime | None = None) -> int:
    """Invoke ``kb learn`` over the day's traces; return the count learned."""
    import subprocess

    proc = subprocess.run(
        [sys.executable, "-m", "kb", "learn", "--window-hours", str(NIGHTLY_WINDOW_HOURS)],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"kb learn failed: {proc.stderr.strip()}")
    match = re.search(r"learned=(\d+)", proc.stdout)
    return int(match.group(1)) if match else 0


def _is_mechanical(pattern: dict) -> bool:
    """A pattern is mechanical when its steps are all tool calls with no prose."""
    steps = pattern.get("steps", [])
    return bool(steps) and