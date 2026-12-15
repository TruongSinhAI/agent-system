```python
"""`kb insights` — cluster knowledge entries by task signature and report recurring patterns.

Clusters stored knowledge entries by their ``task_signature``, ranks the resulting
shapes by frequency, and renders a markdown report containing:

* the top-10 repeated task shapes,
* average duration / token cost per shape,
* a generated "playbook" section per pattern.

With ``--emit-prompts`` the top patterns are also written to
``config/prompts/playbooks.md`` so they can be injected into the planner prompt.
"""

from __future__ import annotations

import argparse
import json
import statistics
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence

DEFAULT_WINDOW = "7d"
DEFAULT_MIN_COUNT = 3
TOP_N = 10
PLAYBOOKS_PATH = Path("config/prompts/playbooks.md")

_WINDOWS = {
    "d": timedelta(days=1),
    "w": timedelta(weeks=1),
    "m": timedelta(days=30),
    "h": timedelta(hours=1),
}


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #
@dataclass
class Entry:
    """A single knowledge entry as read from the knowledge store."""

    task_signature: str
    duration_s: float = 0.0
    tokens: int = 0
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    outcome: str = "unknown"
    notes: str = ""


@dataclass
class Cluster:
    """All entries sharing one task_signature."""

    signature: str
    entries: List[Entry] = field(default_factory=list)

    @property
    def count(self) -> int:
        return len(self.entries)

    @property
    def avg_duration_s(self) -> float:
        return statistics.fmean(e.duration_s for e in self.entries) if self.entries else 0.0

    @property
    def avg_tokens(self) -> float:
        return statistics.fmean(float(e.tokens) for e in self.entries) if self.entries else 0.0

    @property
    def success_rate(self) -> float:
        if not self.entries:
            return 0.0
        ok = sum(1 for e in self.entries if e.outcome == "success")
        return ok / len(self.entries)


# --------------------------------------------------------------------------- #
# Loading
# --------------------------------------------------------------------------- #
def parse_window(spec: str) -> timedelta:
    """Parse ``7d`` / ``2w`` / ``30m`` / ``12h`` into a timedelta."""
    spec = (spec or "").strip().lower()
    if not spec:
        return _WINDOWS["d"] * 7
    unit, _, digits = spec.partition("")
    try:
        amount = int(digits)
    except ValueError as exc:  # pragma: no cover - defensive
        raise argparse.ArgumentTypeError(f"invalid window: {spec!r}") from exc
    key = spec[-1]
    if key not in _WINDOWS:
        raise argparse.ArgumentTypeError(f"invalid window unit in {spec!r}")
    return _WINDOWS[key] * amount


def load_entries(store: Path) -> List[Entry]:
    """Read knowledge entries from a JSONL store, tolerating missing files."""
    if not store.exists():
        return []
    entries: List[Entry] = []
    with store.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            sig = rec.get("task_signature") or rec.get("signature") or "unspecified"
            created = rec.get("created_at") or rec.get("ts")
            try:
                when = datetime.fromisoformat(str(created)) if created else datetime.now(timezone.utc)
            except ValueError:
                when = datetime.now(timezone.utc)
            entries.append(
                Entry(
                    task_signature=str(sig),
                    duration_s=float(rec.get("duration_s", 0.0) or 0.0),
                    tokens=int(rec.get("tokens", 0) or 0),
                    created_at=when,
                    outcome=str(rec.get("outcome", "unknown")),
                    notes=str(rec.get("notes", "")),
                )
            )
    return entries


# --------------------------------------------------------------------------- #
# Clustering + ranking
# --------------------------------------------------------------------------- #
def cluster(entries: Iterable[Entry], window: timedelta, min_count: int) -> List[Cluster]:
    cutoff = datetime.now(timezone.utc) - window
    buckets: Dict[str, List[Entry]] = defaultdict(list)
    for e in entries:
        if e.created_at < cutoff:
            continue
        buckets[e.task_signature].append(e)
    clusters = [Cluster(signature=sig, entries=es) for sig, es in buckets.items() if len(es) >= min_count]
    clusters.sort(key=lambda c: (-c.count, -c.avg_tokens))
    return clusters


def playbook_for(cluster: Cluster) -> List[str]:
    """Generate a short, actionable playbook for one recurring pattern."""
    lines = [
        f"- Trigger: task shape matching `{cluster.signature}`",
        f"- Expected cost: ~{cluster.avg_duration_s:.1f}s, ~{cluster.avg_tokens:.0f} tokens",
        f"- Reliability: {cluster.success_rate * 100:.0f}% success over {cluster.count} runs",
    ]
    if cluster.success_rate < 0.8:
        lines.append("- Pre-flight: verify inputs and re-check the failing step before rerunning")
    if cluster.avg_tokens > 4000:
        lines.append("- Budget: split the task or trim context to stay under the token ceiling")
    lines.append("- Cache the resolved plan and reuse it for identical signatures")
    return lines


# --------------------------------------------------------------------------- #
# Rendering
# --------------------------------------------------------------------------- #
def render_report(clusters: Sequence[Cluster], window: str, min_count: int) -> str:
    top = clusters[:TOP_N]
    out: List[str] = [
        "# KB Insights",
        "",
        f"_Window: {window} · min-count: {min_count} · patterns: {len(clusters)}_",
        "",
        "## Top repeated task shapes",
        "",
        "| # | Task signature | Runs | Avg duration (s) | Avg tokens | Success |",
        "|---|----------------|------|------------------|------------|---------|",
    ]
    for i, c in enumerate(top, 1):
        out.append(
            f"| {i} | `{c.signature}` | {c.count} | {c.avg_duration_s:.1f} | "
            f"{c.avg_tokens:.0f} | {c.success_rate * 100:.0f}% |"
        )
    out += ["", "## Playbooks", ""]
    for c in top:
        out.append(f"### {c.signature}")
        out.extend(playbook_for(c))
        out.append("")
    return "\n".join(out).rstrip() + "\n"


def emit_prompts(clusters: Sequence[Cluster], path: Path) -> Path:
    top = clusters[:TOP_N]
    blocks = [f"## {c.signature}" for c in top]
    body = "\n".join(
        block + "\n" + "\n".join(playbook_for(c)) + ""
        for block, c in zip(blocks, top)
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "# Playbooks (generated by `kb insights --emit-prompts`)\n\n"
        "Inject into the planner prompt as recurring-task guidance.\n\n" + body,
        encoding="utf-8",
    )
    return path


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def add_parser(subparsers) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "insights",
        help="Cluster knowledge entries by task_signature and report recurring patterns",
    )
    p.add_argument("--window", default=DEFAULT_WINDOW, help="