```python
#!/usr/bin/env python3
"""
kb -- knowledge-base CLI.

Commands
--------
  kb harvest [--dry-run] [-n N] [--min-successes K] [--since DAYS]
             [--quality-threshold F] [--quiet] [--install-cron]
  kb harvest [--window 7d] [--min-count 3] [--dry-run] [--promote <slug>]
  kb approve <id> [<id> ...]
  kb reject  <id> [<id> ...]
  kb list [--status candidate|live|rejected]
  kb show <id>

`kb harvest` walks the last N completed tasks (default N=200), clusters them by
task-type signature (normalized prompt template + tool sequence), and for every
cluster with >= 3 successes writes a candidate knowledge entry:

    {task_signature, winning_tool_sequence, avg_quality_score, avg_latency,
     example_inputs, example_outputs, created_from: 'auto-harvest'}

Candidates land in `knowledge/candidates.yaml` and stay inert until a human runs
`kb approve <id>`, which promotes them into the live knowledge base
(`knowledge/knowledge.yaml`).

`kb harvest --dry-run` prints the clusters/candidates that would be written and
touches nothing on disk.

`kb harvest --window 7d --min-count 3` is the playbook harvester. It reads
`knowledge/base.jsonl`, clusters entries by embedding similarity of
`normalized_intent`, and for every cluster whose `occurrence_count >= min-count`
emits a draft playbook to `knowledge/playbooks/<slug>.md` containing:

    * the canonical intent (most frequent normalized_intent in the cluster)
    * the tool sequence that succeeded most often
    * median duration
    * median token cost
    * a copy-paste prompt template with {{slots}} inferred from the variable
      substrings shared by the cluster's raw intents

`kb harvest --dry-run` prints those clusters before writing anything.
`kb harvest --promote <slug>` marks `knowledge/playbooks/<slug>.md` active so the
planner injects it into future matching tasks.

Nightly cron entry (installed with `kb harvest --install-cron`, or paste by hand):

    # kb knowledge harvest -- nightly, 03:15 local
    15 3 * * * cd /srv/agent && /usr/bin/env python3 tools/kb.py harvest --quiet >> var/log/kb-harvest.log 2>&1
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# paths & defaults
# --------------------------------------------------------------------------- #

ROOT = Path(os.environ.get("KB_ROOT", Path.cwd()))
TASKS_PATH = ROOT / "tasks" / "completed.yaml"
CANDIDATES_PATH = ROOT / "knowledge" / "candidates.yaml"
KNOWLEDGE_PATH = ROOT / "knowledge" / "knowledge.yaml"
STATE_PATH = ROOT / "knowledge" / ".harvest-state.json"

BASE_PATH = ROOT / "knowledge" / "base.jsonl"
PLAYBOOKS_DIR = ROOT / "knowledge" / "playbooks"

DEFAULT_HARVEST_LIMIT = 20
DEFAULT_PLAYBOOK_WINDOW = "7d"
DEFAULT_PLAYBOOK_MIN_COUNT = 3

EMBEDDING_DIM = 256
SIMILARITY_THRESHOLD = 0.72

# --------------------------------------------------------------------------- #
# playbooks: base.jsonl harvesting
# --------------------------------------------------------------------------- #

_WINDOW_RE = re.compile(r"^\s*(\d+)\s*([smhdw])\s*$", re.IGNORECASE)
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}

_SLOT_TOKEN = re.compile(r"\{\{([a-zA-Z0-9_]+)\}\}")


def parse_window(spec: str) -> timedelta:
    """Parse a window spec like '7d', '36h', '30m' into a timedelta."""
    match = _WINDOW_RE.match(spec or "")
    if not match:
        raise SystemExit(f"kb harvest: bad --window {spec!r} (expected e.g. 7d)")
    return timedelta(seconds=int(match.group(1)) * _UNIT_SECONDS[match.group(2).lower()])


def slugify(text: str, max_len: int = 48) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:max_len].rstrip("-") or "playbook"


def _tokens(text: str) -> List[str]:
    return [t for t in re.split(r"[^a-z0-9]+", text.lower()) if len(t) > 1]


def embed(text: str) -> List[float]:
    """Deterministic hashed bag-of-words embedding (no external deps)."""
    vec = [0.0] * EMBEDDING_DIM
    for token in _tokens(text):
        digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
        idx = int.from_bytes(digest[:4], "big") % EMBEDDING_DIM
        sign = 1.0 if digest[4] & 1 else -1.0
        vec[idx] += sign
    norm = sum(v * v for v in vec) ** 0.5
    if norm:
        vec = [v / norm for v in vec]
    return vec


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


def read_base(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    entries: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as handle:
        for lineno, line in enumerate(handle, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError as exc:
                print(f"kb harvest: skipping {path.name}:{lineno}: {exc}", file=sys.stderr)
    return entries


def within_window(entry: Dict[str, Any], cutoff: datetime) -> bool:
    stamp = entry.get("ts") or entry.get("created_at") or entry.get("timestamp")
    if not stamp:
        return True
    try:
        dt = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return True
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt >= cutoff


def cluster_by_intent(entries: Sequence[Dict[str, Any]]) -> List[List[Dict[str, Any]]]:
    """Greedy single-pass clustering on cosine similarity of intent embeddings."""
    clusters: List[List[Dict[str, Any]]] = []
    centroids: List[List[float]] = []
    for entry in entries:
        vec = embed(str(entry.get("normalized_intent") or ""))
        best, best_sim = -1, -1.0
        for idx, centroid in enumerate(centroids):
            sim = cosine(vec, centroid)
            if sim > best_sim:
                best, best_sim = idx, sim
        if best >= 0 and best_sim >= SIMILARITY_THRESHOLD:
            clusters[best].append(entry)
            members = len(clusters[best])
            centroids[best] = [
                (c * (members - 1) + v) / members for c, v in zip(centroids[best], vec)
            ]
        else:
            clusters.append([entry])
            centroids.append(vec)
    return clusters


def median(values: Sequence[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(