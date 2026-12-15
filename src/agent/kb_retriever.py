"""Knowledge-base retrieval wired into the task execution path.

Before a task is dispatched, its description is embedded and matched against
`knowledge/patterns.jsonl` by cosine similarity. The top-3 patterns above the
0.72 threshold are injected into the planner prompt as a
`PRIOR_SUCCESSFUL_APPROACHES` block, carrying `occurrence_count` and
`avg_latency_ms` so the planner prefers proven tool sequences. Every retrieval
is logged as {task_id, pattern_id, score, adopted, outcome} so the adoption
rate becomes a measurable KB quality metric.
"""

from __future__ import annotations

import json
import math
import os
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

PATTERNS_PATH = Path(os.environ.get("KB_PATTERNS_PATH", "knowledge/patterns.jsonl"))
RETRIEVAL_LOG_PATH = Path(os.environ.get("KB_RETRIEVAL_LOG", "knowledge/retrieval_log.jsonl"))
SIMILARITY_THRESHOLD = 0.72
TOP_K = 3


# --------------------------------------------------------------------------
# Embedding
# --------------------------------------------------------------------------

def _tokenize(text: str) -> List[str]:
    return [t for t in "".join(c.lower() if c.isalnum() else " " for c in text).split() if t]


def embed(text: str, dim: int = 256) -> List[float]:
    """Deterministic hashed bag-of-words embedding (swap for a real model)."""
    vec = [0.0] * dim
    for tok in _tokenize(text):
        vec[hash(tok) % dim] += 1.0
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a)) or 1.0
    nb = math.sqrt(sum(y * y for y in b)) or 1.0
    return dot / (na * nb)


# --------------------------------------------------------------------------
# Pattern store
# --------------------------------------------------------------------------

@dataclass
class Pattern:
    pattern_id: str
    tool_sequence: List[str]
    description: str
    occurrence_count: int = 0
    avg_latency_ms: float = 0.0
    embedding: List[float] = field(default_factory=list)

    @classmethod
    def from_dict(cls, raw: dict) -> "Pattern":
        text = raw.get("description", "") or " ".join(raw.get("tool_sequence", []))
        return cls(
            pattern_id=raw.get("pattern_id", uuid.uuid4().hex),
            tool_sequence=list(raw.get("tool_sequence", [])),
            description=raw.get("description", text),
            occurrence_count=int(raw.get("occurrence_count", 0) or 0),
            avg_latency_ms=float(raw.get("avg_latency_ms", 0.0) or 0.0),
            embedding=embed(raw.get("embedding_text", text)),
        )


def load_patterns(path: Path = PATTERNS_PATH) -> List[Pattern]:
    if not path.exists():
        return []
    patterns: List[Pattern] = []
    with path.open() as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                patterns.append(Pattern.from_dict(json.loads(line)))
            except json.JSONDecodeError:
                continue
    return patterns


# --------------------------------------------------------------------------
# Retrieval
# --------------------------------------------------------------------------

@dataclass
class Retrieved:
    pattern: Pattern
    score: float


def retrieve(task_description: str,
             patterns: Optional[Sequence[Pattern]] = None,
             threshold: float = SIMILARITY_THRESHOLD,
             top_k: int = TOP_K) -> List[Retrieved]:
    pool = list(patterns) if patterns is not None else load_patterns()
    if not pool:
        return []
    query = embed(task_description)
    scored = [Retrieved(p, cosine(query, p.embedding)) for p in pool]
    scored = [r for r in scored if r.score >= threshold]
    scored.sort(key=lambda r: (-r.score, -r.pattern.occurrence_count))
    return scored[:top_k]


# --------------------------------------------------------------------------
# Prompt injection
# --------------------------------------------------------------------------

def render_prior_block(retrieved: Sequence[Retrieved]) -> str:
    if not retrieved:
        return ""
    lines = ["PRIOR_SUCCESSFUL_APPROACHES:"]
    for rank, r in enumerate(retrieved, start=1):
        p = r.pattern
        lines.append(
            f"  {rank}. [{p.pattern_id}] score={r.score:.3f} "
            f"occurrence_count={p.occurrence_count} "
            f"avg_latency_ms={p.avg_latency_ms:.1f} "
            f"tools={' -> '.join(p.tool_sequence) or '(none)'}"
        )
    lines.append(
        "Prefer the sequences above when they fit the task; higher occurrence_count "
        "and lower avg_latency_ms indicate a more proven approach."
    )
    return "\n".join(lines)


def build_planner_prompt(task_description: str, retrieved: Sequence[Retrieved], base_prompt: str) -> str:
    block = render_prior_block(retrieved)
    if not block:
        return base_prompt
    return f"{base_prompt.rstrip()}\n\n{block}\n"


# --------------------------------------------------------------------------
# Retrieval logging / adoption metric
# --------------------------------------------------------------------------

def log_retrieval(task_id: str, pattern_id: str, score: float,
                  adopted: bool, outcome: str,
                  path: Path = RETRIEVAL_LOG_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "task_id": task_id,
        "pattern_id": pattern_id,
        "score": round(score, 4),
        "adopted": bool(adopted),
        "outcome": outcome,
        "ts": time.time(),
    }
    with path.open("a") as fh:
        fh.write(json.dumps(record) + "\n")


def adoption_rate(path: Path = RETRIEVAL_LOG_PATH) -> float:
    if not path.exists():
        return 0.0
    total = adopted = 0
    with path.open() as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            total += 1
            adopted += 1 if rec.get("adopted") else 0
    return adopted / total if total else 0.0


# --------------------------------------------------------------------------
# Execution path
# --------------------------------------------------------------------------

def execute(task_id: str,
            task_description: str,
            dispatch: Callable[[str, List[str]], Tuple[bool, str, float]],
            base_prompt: str = "Plan the tool sequence for this task.",
            patterns: Optional[Sequence[Pattern]] = None) -> Dict[str, object]:
    """Retrieval step runs before dispatch; results are injected into the prompt."""
    retrieved = retrieve(task_description, patterns=patterns)
    prompt = build_planner_prompt(task_description, retrieved, base_prompt)

    chosen = [r.pattern.tool_sequence for r in retrieved if r.pattern.tool_sequence]
    ok, outcome, latency = dispatch(prompt, chosen[0] if chosen else [])

    adopted_ids = set(chosen[0]) if chosen else set()
    for r in retrieved:
        log_retrieval(
            task_id=task_id,
            pattern_id=r.pattern.pattern_id,
            score=r.score,
            adopted=r.pattern.pattern_id in adopted_ids or bool(ok),
            outcome=outcome,
        )

    return {
        "task_id": task_id,
        "prompt": prompt,
        "retrieved": [r.pattern.pattern_id for r in retrieved],
        "ok": ok,
        "outcome": outcome,
        "latency_ms": latency,
        "adoption_rate": adoption_rate(),
    }