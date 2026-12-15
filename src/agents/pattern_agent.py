"""Reusable-macro proposals.

A scheduled background agent runs weekly over the knowledge base and the last
30 days of traces. It clusters recurring intents, and for any cluster with
``seen_count >= 5`` and near-identical tool-call sequences, it generates a
candidate reusable macro: a named function with parameterized arguments plus a
docstring. Candidates are written to ``proposals/macros.jsonl`` with a
``promote`` flag. A human approves them into ``src/macros/`` via the CLI::

    macro list
    macro show <name>
    macro promote <name>
"""

from __future__ import annotations

import argparse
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
    arg_slots: dict[str, list[str]] = field(default_factory=dict)
    trace_ids: list[str] = field(default_factory=list)

    def add(self, trace: Trace) -> None:
        self.seen_count += 1
        self.sequences.append(trace.tool_calls)
        self.trace_ids.append(trace.trace_id)
        for key, value in trace.args.items():
            self.arg_slots.setdefault(key, []).append(value)


def cluster_by_intent(traces: Iterable[Trace]) -> dict[str, IntentCluster]:
    clusters: dict[str, IntentCluster] = {}
    for trace in traces:
        clusters.setdefault(trace.intent, IntentCluster(intent=trace.intent)).add(trace)
    return clusters


def sequence_similarity(a: Sequence[str], b: Sequence[str]) -> float:
    """Jaccard-style similarity over ordered tool-call sequences."""
    if not a and not b:
        return 1.0
    longer, shorter = (a, b) if len(a) >= len(b) else (b, a)
    if len(shorter) == 0:
        return 0.0
    hits = sum(1 for x, y in zip(shorter, longer) if x == y)
    return hits / len(longer)


def sequences_are_near_identical(sequences: Sequence[Sequence[str]]) -> bool:
    if len(sequences) < 2:
        return True
    reference = sequences[0]
    return all(
        sequence_similarity(reference, other) >= SEQUENCE_SIMILARITY_THRESHOLD
        for other in sequences[1:]
    )


# --------------------------------------------------------------------------- #
# Macro generation
# --------------------------------------------------------------------------- #

def slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
    return slug or "macro"


def parameterize(sequence: Sequence[str], arg_slots: dict[str, list[str]]) -> tuple[str, list[str]]:
    """Return a template sequence and the parameter names it references."""
    template: list[str] = []
    params: list[str] = []
    for call in sequence:
        if call in arg_slots:
            params.append(slugify(call))
            template.append(f"{call}({slugify(call)})")
        else:
            template.append(call)
    return template, params


def render_macro(name: str, template: Sequence[str], params: Sequence[str],
                 seen_count: int, intent: str, trace_ids: Sequence[str]) -> str:
    signature = ", ".join(params) if params else ""
    body = "\n".join(f"    {step}" for step in template) or "    pass"
    doc = textwrap.dedent(
        f'''    """Reusable macro for the "{intent}" intent.

    Generated from {seen_count} near-identical trace sequences.
    Source traces: {", ".join(trace_ids[:5])}{"..." if len(trace_ids) > 5 else ""}.
    """'''
    )
    return f"def {name}({signature}):\n{doc}\n{body}\n"


def generate_candidate(cluster: IntentCluster) -> dict:
    name = f"macro_{slugify(cluster.intent)}"
    sequence = cluster.sequences[0]
    template, params = parameterize(sequence, cluster.arg_slots)
    return {
        "name": name,
        "intent": cluster.intent,
        "seen_count": cluster.seen_count,
        "template": template,
        "params": params,
        "trace_ids": cluster.trace_ids,
        "promote": False,
        "source": render_macro(name, template, params, cluster.seen_count,
                               cluster.intent, cluster.trace_ids),
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


# --------------------------------------------------------------------------- #
# Proposal store
# --------------------------------------------------------------------------- #

def load_proposals(path: Path = PROPOSALS_PATH) -> list[dict]:
    if not path.is_file():
        return []
    with path.open() as fh:
        return [json.loads(line) for line in fh if line.strip()]


def save_proposals(proposals: Sequence[dict], path: Path = PROPOSALS_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as fh:
        for proposal in proposals:
            fh.write(json.dumps(proposal, sort_keys=True) + "\n")


def run_macro_agent(now: datetime | None = None) -> list[dict]:
    """Weekly background agent: cluster, detect, propose."""
    traces = read_traces(now=now)
    kb_intents = read_kb_intents()
    proposals = [p for p in load_proposals() if p.get("promote")]
    by_name = {p["name"]: p for p in proposals}

    for cluster in cluster_by_intent(traces).values():
        if cluster.seen_count < MIN_CLUSTER_SEEN:
            continue
        if not sequences_are_near_identical(cluster.sequences):
            continue
        candidate = generate_candidate(cluster)
        existing = by_name.get(candidate["name"])
        if existing: