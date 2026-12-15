"""post_task_kb.py — automatic post-task knowledge base hook.

Writes one knowledge base entry per completed task whenever the KB density
falls below a threshold, deduplicating by prompt signature (cosine >= 0.88).
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Iterable, Sequence

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

KB_PATH = Path(".agent/kb.jsonl")
DENSITY_THRESHOLD = 0.12          # entries / distinct-pattern capacity
COSINE_THRESHOLD = 0.88           # dedup similarity cutoff
EMBED_DIM = 384

_TOKEN_RE = re.compile(r"\b\d[\d,._]*\b")
_ID_RE = re.compile(r"\b(?:[0-9a-f]{8,}|[A-Za-z]{2,}-\d{3,})\b", re.I)
_WS_RE = re.compile(r"\s+")


# --------------------------------------------------------------------------
# Prompt normalization + embedding
# --------------------------------------------------------------------------

def normalize_prompt(prompt: str) -> str:
    """Strip numbers and IDs so near-identical instructions collide."""
    text = prompt.lower()
    text = _TOKEN_RE.sub("<num>", text)
    text = _ID_RE.sub("<id>", text)
    text = _WS_RE.sub(" ", text).strip()
    return text


def embed(text: str) -> list[float]:
    """Deterministic hashing embedding (swap for a real model in prod)."""
    vec = [0.0] * EMBED_DIM
    for tok in text.split():
        h = int.from_bytes(hashlib.blake2b(tok.encode(), digest_size=8).digest(), "big")
        vec[h % EMBED_DIM] += 1.0
    norm = sum(v * v for v in vec) ** 0.5 or 1.0
    return [v / norm for v in vec]


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


# --------------------------------------------------------------------------
# Entry
# --------------------------------------------------------------------------

@dataclass
class KBEntry:
    task_type: str
    prompt_signature: str
    embedding: list[float]
    tools_invoked: list[str]
    token_count: int
    wall_clock_ms: int
    outcome: str
    created_at: float = field(default_factory=time.time)
    hits: int = 1


# --------------------------------------------------------------------------
# Store
# --------------------------------------------------------------------------

class KnowledgeBase:
    def __init__(self, path: Path = KB_PATH) -> None:
        self.path = path
        self.entries: list[KBEntry] = []
        if self.path.exists():
            for line in self.path.read_text().splitlines():
                if line.strip():
                    self.entries.append(KBEntry(**json.loads(line)))

    # -- density -----------------------------------------------------------
    @property
    def density(self) -> float:
        if not self.entries:
            return 0.0
        return len({e.prompt_signature for e in self.entries}) / max(len(self.entries), 1)

    def below_threshold(self) -> bool:
        return self.density < DENSITY_THRESHOLD

    # -- dedup -------------------------------------------------------------
    def find_near_duplicate(self, vec: list[float]) -> KBEntry | None:
        best, best_sim = None, 0.0
        for e in self.entries:
            sim = cosine(vec, e.embedding)
            if sim > best_sim:
                best, best_sim = e, sim
        return best if best_sim >= COSINE_THRESHOLD else None

    # -- write -------------------------------------------------------------
    def append(self, entry: KBEntry) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a") as fh:
            fh.write(json.dumps(asdict(entry)) + "\n")
        self.entries.append(entry)

    def record(self, task_type: str, prompt: str, tools: Iterable[str],
               token_count: int, wall_clock_ms: int, outcome: str) -> KBEntry | None:
        """Post-task hook body. Returns the written/merged entry, or None."""
        if not self.below_threshold():
            return None
        sig = normalize_prompt(prompt)
        vec = embed(sig)
        dup = self.find_near_duplicate(vec)
        if dup is not None:
            dup.hits += 1
            dup.token_count = min(dup.token_count, token_count)
            dup.wall_clock_ms = min(dup.wall_clock_ms, wall_clock_ms)
            return dup
        entry = KBEntry(
            task_type=task_type,
            prompt_signature=sig,
            embedding=vec,
            tools_invoked=sorted(set(tools)),
            token_count=token_count,
            wall_clock_ms=wall_clock_ms,
            outcome=outcome.strip().split("\n")[0][:200],
        )
        self.append(entry)
        return entry


def post_task_hook(task_type: str, prompt: str, tools: Iterable[str],
                   token_count: int, wall_clock_ms: int, outcome: str) -> KBEntry | None:
    return KnowledgeBase().record(task_type, prompt, tools, token_count, wall_clock_ms, outcome)