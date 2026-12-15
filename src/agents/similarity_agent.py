```python
"""reuse_agent.py — ReuseAgent: a pre-flight retrieval/replay step for the task router.

Purpose
-------
Before the router spends any planning/reasoning budget on an incoming request, the
ReuseAgent asks a single question: *have we already solved something like this?*

    request -> embed -> query data/kb/patterns.jsonl -> score
              |
              +-- score > 0.85 -> replay the cached, proven tool sequence directly
                                  (no planning, no reasoning, no re-derivation)
              +-- otherwise     -> fall through to the normal plan/reason path

Every pre-flight check emits one telemetry record carrying:

    kb_hit: true|false
    confidence: <float>            # cosine similarity to the winning pattern
    latency_saved_ms / cost_saved  # only populated on a hit

`kb report` turns that telemetry into the three numbers we actually care about:
hit rate, mean latency saved, and mean cost saved per day.

CLI
---
    python reuse_agent.py kb report [--window-days N] [--json]
    python reuse_agent.py kb learn   # append a confirmed pattern to the KB
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
import time
import uuid
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

KB_PATH = Path(os.environ.get("KB_PATTERNS_PATH", "data/kb/patterns.jsonl"))
TELEMETRY_PATH = Path(os.environ.get("KB_TELEMETRY_PATH", "data/kb/reuse_telemetry.jsonl"))

#: Minimum cosine similarity required to short-circuit planning/reasoning.
REUSE_THRESHOLD = float(os.environ.get("KB_REUSE_THRESHOLD", "0.85"))

#: Embedding provider. Replace with a real model; the default is a deterministic
#: hashing embedder so the module is testable without network access.
EmbedFn = Callable[[str], Sequence[float]]


# --------------------------------------------------------------------------- #
# Embeddings
# --------------------------------------------------------------------------- #

def _tokenize(text: str) -> List[str]:
    out: List[str] = []
    buf: List[str] = []
    for ch in text.lower():
        if ch.isalnum() or ch == "_":
            buf.append(ch)
        else:
            if buf:
                out.append("".join(buf))
                buf = []
    if buf:
        out.append("".join(buf))
    return out


def hashing_embedder(text: str, dim: int = 512) -> List[float]:
    """Deterministic bag-of-words hashing embedding.

    Stand-in for a real sentence encoder. Swap in a model-backed callable with the
    same ``(str) -> Sequence[float]`` signature and everything downstream works
    unchanged (including the cached vectors, which are keyed by model id).
    """
    vec = [0.0] * dim
    tokens = _tokenize(text)
    for i, tok in enumerate(tokens):
        h = int(hashlib.sha256(f"{tok}:{i % 3}".encode()).hexdigest(), 16)
        vec[h % dim] += 1.0
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


# --------------------------------------------------------------------------- #
# Model
# --------------------------------------------------------------------------- #

@dataclass
class ToolStep:
    """One proven step in a cached tool sequence."""

    tool: str
    args: Dict[str, Any] = field(default_factory=dict)
    #: Optional templated args; ``{prev.output.<path>}`` style refs resolved at replay.
    args_template: Dict[str, Any] = field(default_factory=dict)
    timeout_s: float = 30.0
    retries: int = 0

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "ToolStep":
        return cls(
            tool=str(raw["tool"]),
            args=dict(raw.get("args") or {}),
            args_template=dict(raw.get("args_template") or {}),
            timeout_s=float(raw.get("timeout_s", 30.0)),
            retries=int(raw.get("retries", 0)),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "tool": self.tool,
            "args": self.args,
            "args_template": self.args_template,
            "timeout_s": self.timeout_s,
            "retries": self.retries,
        }


@dataclass
class Pattern:
    """A cached, already-validated solution for a class of requests."""

    pattern_id: str
    intent: str
    example_queries: List[str] = field(default_factory=list)
    tool_sequence: List[ToolStep] = field(default_factory=list)
    embedding: Optional[List[float]] = None
    #: Mean wall-clock (ms) the *planner+reasoner* path costs for this intent.
    baseline_latency_ms: float = 0.0
    #: Mean cost (USD) the planner+reasoner path costs for this intent.
    baseline_cost_usd: float = 0.0
    #: Mean wall-clock (ms) of a replay of this pattern.
    replay_latency_ms: float = 0.0
    replay_cost_usd: float = 0.0
    successes: int = 0
    failures: int = 0
    tags: List[str] = field(default_factory=list)
    created_at: str = ""
    updated_at: str = ""

    @property
    def success_rate(self) -> float:
        total = self.successes + self.failures
        return self.successes / total if total else 0.0

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "Pattern":
        return cls(
            pattern_id=str(raw["id"]),
            intent=str(raw.get("intent", "")),
            example_queries=[str(q) for q in raw.get("example_queries", [])],
            tool_sequence=[ToolStep.from_dict(s) for s in raw.get("tool_sequence", [])],
            embedding=raw.get("embedding"),
            baseline_latency_ms=float(raw.get("baseline_latency_ms", 0.0)),
            baseline_cost_usd=float(raw.get("baseline_cost_usd", 0.0)),
            replay_latency_ms=float(raw.get("replay_latency_ms", 0.0)),
            replay_cost_usd=float(raw.get("replay_cost_usd", 0.0)),
            successes=int(raw.get("successes", 0)),
            failures=int(raw.get("failures", 0)),
            tags=[str(t) for t in raw.get("tags", [])],
            created_at=str(raw.get("created_at", "")),
            updated_at=str(raw.get("updated_at", "")),
        )

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        if self.embedding is None:
            d.pop("embedding", None)
        return d


@dataclass
class ReuseDecision:
