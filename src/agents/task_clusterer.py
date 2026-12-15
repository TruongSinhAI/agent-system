"""Task taxonomy: nightly embedding + HDBSCAN clustering, CLI export, planner routing.

Nightly job embeds today's task descriptions, clusters them with HDBSCAN and
writes the resulting taxonomy to ``knowledge/task_taxonomy.json``.  The CLI
exposes ``tasks taxonomy --export markdown`` and the planner agent loads the
taxonomy at startup so new tasks are routed to the cheapest known-good tool
profile for their cluster.
"""

from __future__ import annotations

import argparse
import json
import os
import tempfile
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Iterable, Mapping, Sequence

import numpy as np

try:  # optional dependency, kept soft so imports never break the planner
    from hdbscan import HDBSCAN
except Exception:  # pragma: no cover
    HDBSCAN = None

try:
    from sklearn.cluster import AgglomerativeClustering
except Exception:  # pragma: no cover
    AgglomerativeClustering = None

TAXONOMY_PATH = Path(os.environ.get("TASK_TAXONOMY_PATH", "knowledge/task_taxonomy.json"))
EMBED_MODEL = os.environ.get("TASK_EMBED_MODEL", "sentence-transformers/all-MiniLM-L6-v2")
MIN_CLUSTER_SIZE = 3
SUCCESS_THRESHOLD = 0.6


# --------------------------------------------------------------------------- #
# records
# --------------------------------------------------------------------------- #
@dataclass
class Task:
    task_id: str
    description: str
    tool_profile: str
    duration_s: float
    cost: float
    success: bool
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


@dataclass
class Cluster:
    cluster_id: int
    label: str
    volume: int
    avg_duration: float
    avg_cost: float
    tool_profile: str
    success_rate: float


# --------------------------------------------------------------------------- #
# embedding
# --------------------------------------------------------------------------- #
def embed(texts: Sequence[str]) -> np.ndarray:
    """Embed task descriptions with the configured sentence-transformer model."""
    if not texts:
        return np.zeros((0, 1), dtype=np.float32)
    try:
        from sentence_transformers import SentenceTransformer

        model = SentenceTransformer(EMBED_MODEL)
        return np.asarray(model.encode(list(texts), normalize_embeddings=True), dtype=np.float32)
    except Exception:
        # deterministic hash fallback so the nightly job never dies
        vec = np.zeros((len(texts), 256), dtype=np.float32)
        for i, text in enumerate(texts):
            for ch in text.lower():
                vec[i, ord(ch) % 256] += 1.0
        norms = np.linalg.norm(vec, axis=1, keepdims=True)
        return vec / np.where(norms == 0, 1.0, norms)


# --------------------------------------------------------------------------- #
# clustering
# --------------------------------------------------------------------------- #
def cluster(embeddings: np.ndarray) -> np.ndarray:
    """HDBSCAN cluster labels; -1 marks noise."""
    if len(embeddings) < MIN_CLUSTER_SIZE:
        return np.full(len(embeddings), -1, dtype=int)
    if HDBSCAN is not None:
        labels = HDBSCAN(
            min_cluster_size=MIN_CLUSTER_SIZE,
            metric="euclidean",
        ).fit_predict(embeddings)
        return np.asarray(labels, dtype=int)
    if AgglomerativeClustering is not None:
        return np.asarray(
            AgglomerativeClustering(n_clusters=None, distance_threshold=1.2).fit_predict(embeddings),
            dtype=int,
        )
    return np.full(len(embeddings), -1, dtype=int)


def _label(description: str) -> str:
    words = [w for w in description.lower().split() if len(w) > 3]
    return " ".join(words[:4]).title() or "Unclassified"


def build_clusters(tasks: Sequence[Task], labels: np.ndarray) -> list[Cluster]:
    clusters: list[Cluster] = []
    for cid in sorted({int(l) for l in labels if l >= 0}):
        members = [t for t, l in zip(tasks, labels) if int(l) == cid]
        if not members:
            continue
        profiles = sorted({t.tool_profile for t in members})
        best = min(
            profiles,
            key=lambda p: (
                -np.mean([t.success for t in members if t.tool_profile == p]),
                np.mean([t.cost for t in members if t.tool_profile == p]),
            ),
        )
        clusters.append(
            Cluster(
                cluster_id=cid,
                label=_label(members[0].description),
                volume=len(members),
                avg_duration=round(float(np.mean([t.duration_s for t in members])), 3),
                avg_cost=round(float(np.mean([t.cost for t in members])), 4),
                tool_profile=best,
                success_rate=round(float(np.mean([t.success for t in members])), 3),
            )
        )
    return clusters


# --------------------------------------------------------------------------- #
# nightly job
# --------------------------------------------------------------------------- #
def run_nightly_job(tasks: Iterable[Task], out_path: Path = TAXONOMY_PATH) -> dict:
    """Embed today's tasks, cluster them and write the taxonomy JSON."""
    today = [t for t in tasks if t.created_at.date() == date.today()]
    embeddings = embed([t.description for t in today])
    labels = cluster(embeddings)
    clusters = build_clusters(today, labels)

    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "date": date.today().isoformat(),
        "embed_model": EMBED_MODEL,
        "clusters": [c.__dict__ for c in clusters],
    }

    out_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(out_path.parent), suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2, sort_keys=True)
    os.replace(tmp, out_path)
    return payload


# --------------------------------------------------------------------------- #
# markdown export
# --------------------------------------------------------------------------- #
def to_markdown(payload: Mapping) -> str:
    rows = payload.get("clusters", [])
    lines = [
        f"# Task taxonomy — {payload.get('date', 'n/a')}",
        "",
        "| cluster_id | label | volume | avg_duration | avg_cost | tool_profile | success_rate |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for c in rows:
        lines.append(
            "| {cluster_id} | {label} | {volume} | {avg_duration} | {avg_cost} | "
            "{tool_profile} | {success_rate} |".format(**c)
        )
    lines.append("")
    lines.append(f"_embed model: {payload.get('embed_model', 'n/a')}_")
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- #
# planner integration
# --------------------------------------------------------------------------- #
class PlannerAgent:
    """Loads the taxonomy at startup and routes new tasks to the cheapest
    known-good tool profile for their cluster."""

    def __init__(self, taxonomy_path: Path = TAXONOMY_PATH) -> None:
        self.taxonomy_path = taxonomy_path
        self.taxonomy: dict = {}
        self.load()

    def load(self) -> None:
        if self.taxonomy_path.exists():
            self.taxonomy = json.loads(self.taxonomy_path.read_text(encoding="utf-8"))
        else:
            self.taxonomy = {"clusters": []}

    def route(self, description: str, fallback: str = "default") -> str:
        emb = embed([description])
        label = int(cluster(emb)[0]) if len(emb) else -1
        for c in self.taxonomy.get("clusters", []):
            if c["cluster_id