```python
"""kb synthesize — cluster knowledge entries into playbooks.

Adds the CLI command:

    kb synthesize --window 7d --min-cluster 5

Behaviour
---------
1. Load knowledge entries from the store, restricted to ``--window``.
2. Cluster them by ``(task_type, tool_chain)`` using the embedding index
   (cosine similarity over cached embeddings, with the tool chain as a
   hard partition key).
3. For every cluster with >= ``--min-cluster`` members, emit a playbook
   markdown file at ``knowledge/playbooks/<task_type>.md`` containing:
     * the dominant tool chain
     * median latency and median cost
     * the params that most often differ across members
     * the top 3 observed failure / penalty modes
4. Playbooks are auto-loaded by the dispatcher whenever a matching
   ``task_type`` is detected (see ``load_playbooks``).
5. Print a diff of playbooks created / updated since the last run.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

PLAYBOOK_DIR = Path("knowledge/playbooks")
STATE_FILE = Path("knowledge/.synthesize-state.json")
SIMILARITY_THRESHOLD = 0.72


# --------------------------------------------------------------------------- #
# window parsing
# --------------------------------------------------------------------------- #
def parse_window(spec: str) -> timedelta:
    """Parse a window spec such as ``7d``, ``12h``, ``30m`` or ``90s``."""
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
    spec = spec.strip().lower()
    if not spec or spec[-1] not in units:
        raise ValueError(f"invalid window {spec!r}; use e.g. 7d, 12h, 30m")
    try:
        magnitude = int(spec[:-1])
    except ValueError as exc:  # pragma: no cover - argparse guards this
        raise ValueError(f"invalid window {spec!r}") from exc
    if magnitude <= 0:
        raise ValueError("window must be positive")
    return timedelta(seconds=magnitude * units[spec[-1]])


# --------------------------------------------------------------------------- #
# clustering
# --------------------------------------------------------------------------- #
@dataclass
class Cluster:
    task_type: str
    members: List[dict] = field(default_factory=list)

    @property
    def dominant_tool_chain(self) -> Tuple[str, int]:
        counts = Counter(tuple(e["tool_chain"]) for e in self.members)
        chain, n = counts.most_common(1)[0]
        return (" -> ".join(chain), n)

    @property
    def median_latency(self) -> float:
        return statistics.median(e["latency_ms"] for e in self.members)

    @property
    def median_cost(self) -> float:
        return statistics.median(e["cost_usd"] for e in self.members)

    def differing_params(self, limit: int = 5) -> List[Tuple[str, int, int]]:
        """Params whose value varies most often across cluster members."""
        per_param: Dict[str, Counter] = defaultdict(Counter)
        for entry in self.members:
            for key, value in (entry.get("params") or {}).items():
                per_param[key][json.dumps(value, sort_keys=True)] += 1
        scored = [
            (key, len(values) - 1, sum(values.values()))
            for key, values in per_param.items()
            if len(values) > 1
        ]
        scored.sort(key=lambda row: (-row[1], -row[2]))
        return scored[:limit]

    def top_failure_modes(self, limit: int = 3) -> List[Tuple[str, int]]:
        counter: Counter = Counter()
        for entry in self.members:
            for mode in entry.get("failure_modes") or []:
                counter[mode] += 1
            if entry.get("penalty") and not counter:
                counter[entry["penalty"]] += 1
        return counter.most_common(limit)


def cluster_entries(
    entries: Iterable[dict], index: "EmbeddingIndex"
) -> List[Cluster]:
    """Partition by (task_type, tool_chain), then split by embedding similarity."""
    buckets: Dict[Tuple[str, Tuple[str, ...]], List[dict]] = defaultdict(list)
    for entry in entries:
        buckets[(entry["task_type"], tuple(entry["tool_chain"]))].append(entry)

    clusters: List[Cluster] = []
    for (task_type, _chain), members in buckets.items():
        groups: List[List[dict]] = []
        for entry in members:
            placed = False
            for group in groups:
                if index.similarity(entry, group[0]) >= SIMILARITY_THRESHOLD:
                    group.append(entry)
                    placed = True
                    break
            if not placed:
                groups.append([entry])
        clusters.extend(Cluster(task_type=task_type, members=g) for g in groups)
    return clusters


class EmbeddingIndex:
    """Cosine similarity over cached embeddings, with a lazy loader hook."""

    def __init__(self, vectors: Optional[Dict[str, List[float]]] = None):
        self._vectors: Dict[str, List[float]] = vectors or {}

    def similarity(self, a: dict, b: dict) -> float:
        va, vb = self._vectors.get(a["id"]), self._vectors.get(b["id"])
        if not va or not vb:
            return 0.0
        dot = sum(x * y for x, y in zip(va, vb))
        na = sum(x * x for x in va) ** 0.5
        nb = sum(x * x for x in vb) ** 0.5
        return dot / (na * nb) if na and nb else 0.0


# --------------------------------------------------------------------------- #
# rendering
# --------------------------------------------------------------------------- #
def render_playbook(cluster: Cluster, window: str) -> str:
    chain, chain_n = cluster.dominant_tool_chain
    lines = [
        f"# Playbook: {cluster.task_type}",
        "",
        f"_Generated by `kb synthesize --window {window}` "
        f"on {datetime.now(timezone.utc).isoformat(timespec='seconds')}._",
        "",
        "## Dominant tool chain",
        "",
        f"`{chain}` ({chain_n}/{len(cluster.members)} runs)",
        "",
        "## Median performance",
        "",
        f"- latency: **{cluster.median_latency:.0f} ms**",
        f"- cost: **${cluster.median_cost:.4f}**",
        "",
        "## Params that most often differ",
        "",
    ]
    differing = cluster.differing_params()
    if differing:
        for key, variants, total in differing:
            lines.append(f"- `{key}` — {variants} distinct values across {total} runs")
    else:
        lines.append("- none observed")
    lines += ["", "## Top failure / penalty modes", ""]
    modes = cluster.top_failure_modes()
    if modes:
        for mode, n in modes:
            lines.append(f"- {mode} ({n}x)")
    else:
        lines.append("- none observed")
    lines.append("")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# diff bookkeeping
# --------------------------------------------------------------------------- #
def _load_state() -> Dict[str, str]:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except json.JSONDecodeError:
            return {}
    return {}


def _save_state(state: Dict[str, str]) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2, sort_keys=True))


def diff_playbooks(paths: Sequence[Path]) -> Tuple[List[Path], List[Path]]:
    """Return (created, updated) relative to the previous run's hashes."""
    previous = _load_state()
    created, updated = [], []
    current: Dict[str, str] = {}
    for path in paths:
        digest = _hash(path.read_text())
        current[str(path)] = digest
        if str(path) not in previous:
            created.append(path)
        elif previous[str(path)] != digest