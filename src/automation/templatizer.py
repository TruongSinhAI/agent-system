```python
"""templatize -- weekly pattern-mining job for the `run` CLI.

Invoked as:

    run --cron templatize            # mine + report, write nothing to the registry
    run --cron templatize --apply    # mine, report, and register each candidate
                                     # as a first-class agent type, loadable via
                                     # `run --agent <slug>`

A *signature cluster* is the set of knowledge entries that share the same
`signature` (normalized tool_sequence + prompt shape).  When a cluster has
`hit_count >= MIN_HIT_COUNT` it is considered a recurring pattern and is
emitted as a candidate playbook at `playbooks/<slug>.md`.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import statistics
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------------------

CRON_NAME = "templatize"
CRON_SCHEDULE = "weekly"          # every Monday 03:00 local
MIN_HIT_COUNT = 20                # clusters below this are not candidates
PLAYBOOK_DIR = Path("playbooks")
REGISTRY_PATH = Path("agents.registry.json")
KNOWLEDGE_PATH = Path("knowledge.entries.jsonl")

# Tokens in a prompt that look like caller-supplied values and become {{param}} slots.
SLOT_PATTERNS = [
    re.compile(r"\{\{[^{}]+\}\}"),                       # already-templated
    re.compile(r"%%[A-Za-z_][A-Za-z0-9_]*%%"),
    re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*\}"),
    re.compile(r"<([A-Z][A-Z0-9_]{2,})>"),               # <TARGET_FILE>
    re.compile(r"\b([A-Z][A-Z0-9_]{3,})\b"),             # TARGET_FILE
]
STOPWORD_SLOTS = {"TODO", "NOTE", "ERROR", "OK", "TRUE", "FALSE", "NULL", "N/A"}


# --------------------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------------------

@dataclass
class KnowledgeEntry:
    id: str
    signature: str
    tool_sequence: List[str]
    prompt: str
    duration_s: float
    ts: str
    meta: Dict[str, object] = field(default_factory=dict)


@dataclass
class Cluster:
    signature: str
    entries: List[KnowledgeEntry] = field(default_factory=list)

    @property
    def hit_count(self) -> int:
        return len(self.entries)

    def tool_sequence(self) -> List[str]:
        """Modal tool_sequence across the cluster (ties -> longest, then lexicographic)."""
        counts: Dict[Tuple[str, ...], int] = defaultdict(int)
        for e in self.entries:
            counts[tuple(e.tool_sequence)] += 1
        best = max(counts.items(), key=lambda kv: (kv[1], len(kv[0]), kv[0]))
        return list(best[0])

    def median_duration_s(self) -> float:
        return statistics.median(e.duration_s for e in self.entries)

    def p90_duration_s(self) -> float:
        vals = sorted(e.duration_s for e in self.entries)
        idx = min(len(vals) - 1, int(round(0.9 * (len(vals) - 1))))
        return vals[idx]

    def slug(self) -> str:
        return slugify(self.signature)


@dataclass
class Candidate:
    slug: str
    cluster: Cluster
    path: Path
    tool_sequence: List[str]
    template: str
    median_duration_s: float
    applied: bool = False


# --------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------

def slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    s = re.sub(r"-{2,}", "-", s)
    return s[:64].strip("-") or "unnamed-pattern"


def load_entries(path: Path = KNOWLEDGE_PATH) -> List[KnowledgeEntry]:
    if not path.exists():
        return []
    out: List[KnowledgeEntry] = []
    with path.open("r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError as exc:
                print(f"[templatize] skipping {path}:{lineno}: {exc}")
                continue
            out.append(
                KnowledgeEntry(
                    id=str(rec.get("id", f"L{lineno}")),
                    signature=str(rec.get("signature", "")),
                    tool_sequence=list(rec.get("tool_sequence", [])),
                    prompt=str(rec.get("prompt", "")),
                    duration_s=float(rec.get("duration_s", 0.0)),
                    ts=str(rec.get("ts", "")),
                    meta=dict(rec.get("meta", {})),
                )
            )
    return out


def group_by_signature(entries: Iterable[KnowledgeEntry]) -> Dict[str, Cluster]:
    clusters: Dict[str, Cluster] = defaultdict(Cluster)
    for e in entries:
        if not e.signature:
            continue
        clusters[e.signature].entries.append(e)
    return clusters


def extract_slots(prompt: str) -> List[str]:
    """Return ordered, de-duplicated slot names found in a prompt."""
    names: List[str] = []
    for pat in SLOT_PATTERNS:
        for m in pat.finditer(prompt):
            raw = m.group(0)
            name = raw.strip("{}<>%$").strip()
            if not name or name in STOPWORD_SLOTS:
                continue
            if name not in names:
                names.append(name)
    return names


def build_template(prompt: str) -> Tuple[str, List[str]]:
    """Replace every detected input value with a `{{param}}` slot."""
    template = prompt
    slots: List[str] = []
    for pat in SLOT_PATTERNS:
        def _sub(m: re.Match) -> str:
            raw = m.group(0)
            name = raw.strip("{}<>%$").strip()
            if not name or name in STOPWORD_SLOTS:
                return raw
            if name not in slots:
                slots.append(name)
            return "{{" + name + "}}"
        template = pat.sub(_sub, template)
    return template, slots


def render_playbook(cand: Candidate, generated: str) -> str:
    cl = cand.cluster
    lines = [
        f"---",
        f"type: playbook",
        f"slug: {cand.slug}",
        f"signature: {cl.signature}",
        f"hit_count: {cl.hit_count}",
        f"median_duration_s: {cand.median_duration_s:.2f}",
        f"p90_duration_s: {cl.p90_duration_s():.2f}",
        f"generated: {generated}",
        f"source: run --cron {CRON_NAME}",
        f"---",
        "",
        f"# {cand.slug}",
        "",
        f"Auto-mined from **{cl.hit_count}** knowledge entries sharing signature "
        f"`{cl.signature}`.",
        "",
        "## Tool sequence",
        "",
    ]
    lines += [f"{i + 1}. `{t}`" for i, t in enumerate(cand.tool_sequence)] or ["(none observed)"]
    lines += [
        "",
        "## Prompt template