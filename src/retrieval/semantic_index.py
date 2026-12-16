"""Knowledge-base retrieval layer + planner integration.

Retrieval
---------
`kb search "<query>" -k 5` ranks entries by embedding similarity blended with
recency decay:

    score = sim * 0.7 + recency * 0.3

Planner
-------
Before executing a task the planner injects up to 3 matched entries into the
system prompt as a "Prior successful approaches" block.

Audit
-----
`--explain` prints which entries were injected and why, so retrieval quality
is auditable.

Usage
-----
    kb add --title "..." --body "..." --tags a,b
    kb search "how to retry flaky tests" -k 5
    kb search "how to retry flaky tests" -k 5 --explain
    kb plan "how to retry flaky tests" --explain
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
import time
import unicodedata
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Iterable, Sequence

# --------------------------------------------------------------------------- #
# Scoring constants
# --------------------------------------------------------------------------- #

SIM_WEIGHT = 0.7
RECENCY_WEIGHT = 0.3
MAX_INJECTED = 3
DEFAULT_K = 5
HALF_LIFE_DAYS = 30.0
DAY_SECONDS = 86_400.0


# --------------------------------------------------------------------------- #
# Text -> vector
# --------------------------------------------------------------------------- #

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_STOPWORDS = frozenset(
    """a an and are as at be by for from how i in is it of on or that the to
    was we what when where which who why will with you your""".split()
)


def tokenize(text: str) -> list[str]:
    text = unicodedata.normalize("NFKC", text or "").lower()
    return [t for t in _TOKEN_RE.findall(text) if t not in _STOPWORDS]


def embed(text: str) -> dict[str, float]:
    """Deterministic hashed bag-of-words embedding (no external deps)."""
    vec: dict[str, float] = {}
    tokens = tokenize(text)
    if not tokens:
        return vec
    for tok in tokens:
        vec[tok] = vec.get(tok, 0.0) + 1.0
    norm = math.sqrt(sum(v * v for v in vec.values())) or 1.0
    return {k: v / norm for k, v in vec.items()}


def cosine(a: dict[str, float], b: dict[str, float]) -> float:
    if not a or not b:
        return 0.0
    small, large = (a, b) if len(a) <= len(b) else (b, a)
    return sum(v * large.get(k, 0.0) for k, v in small.items())


# --------------------------------------------------------------------------- #
# Records
# --------------------------------------------------------------------------- #


@dataclass
class KBEntry:
    id: str
    title: str
    body: str
    tags: list[str] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    vector: dict[str, float] = field(default_factory=dict)

    def text(self) -> str:
        return f"{self.title}\n{self.body}\n{' '.join(self.tags)}"

    def age_days(self, now: float | None = None) -> float:
        return max(0.0, ((now or time.time()) - self.created_at) / DAY_SECONDS)

    def recency(self, now: float | None = None) -> float:
        """Exponential decay: 1.0 when fresh, ~0.5 per half-life."""
        days = self.age_days(now)
        return math.pow(0.5, days / HALF_LIFE_DAYS)


@dataclass
class Hit:
    entry: KBEntry
    sim: float
    recency: float
    score: float
    shared_terms: list[str]


# --------------------------------------------------------------------------- #
# Store
# --------------------------------------------------------------------------- #


class KnowledgeBase:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.entries: list[KBEntry] = []
        self._load()

    # -- persistence ------------------------------------------------------ #

    def _load(self) -> None:
        if not self.path.exists():
            return
        for line in self.path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            raw = json.loads(line)
            self.entries.append(
                KBEntry(
                    id=raw["id"],
                    title=raw["title"],
                    body=raw["body"],
                    tags=raw.get("tags", []),
                    created_at=raw.get("created_at", time.time()),
                    vector=raw.get("vector") or embed(raw["title"] + "\n" + raw["body"]),
                )
            )

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("w", encoding="utf-8") as fh:
            for e in self.entries:
                fh.write(json.dumps(asdict(e), ensure_ascii=False) + "\n")

    # -- writes ----------------------------------------------------------- #

    def add(self, title: str, body: str, tags: Sequence[str] = ()) -> KBEntry:
        entry = KBEntry(
            id=f"kb-{len(self.entries) + 1:05d}-{int(time.time())}",
            title=title.strip(),
            body=body.strip(),
            tags=[t.strip() for t in tags if t.strip()],
            created_at=time.time(),
        )
        entry.vector = embed(entry.text())
        self.entries.append(entry)
        self.save()
        return entry

    # -- retrieval -------------------------------------------------------- #

    def search(self, query: str, k: int = DEFAULT_K, now: float | None = None) -> list[Hit]:
        qvec = embed(query)
        hits: list[Hit] = []
        for entry in self.entries:
            sim = cosine(qvec, entry.vector)
            if sim <= 0.0:
                continue
            rec = entry.recency(now)
            hits.append(
                Hit(
                    entry=entry,
                    sim=sim,
                    recency=rec,
                    score=sim * SIM_WEIGHT + rec * RECENCY_WEIGHT,
                    shared_terms=sorted(set(qvec) & set(entry.vector)),
                )
            )
        hits.sort(key=lambda h: h.score, reverse=True)
        return hits[: max(0, k)]


# --------------------------------------------------------------------------- #
# Planner
# --------------------------------------------------------------------------- #

SYSTEM_PROMPT = """You are a planning agent. Decompose the task into concrete,
verifiable steps. Prefer approaches that have already succeeded on similar
tasks. Never invent a step you cannot check."""

PRIOR_BLOCK = """Prior successful approaches:
{entries}"""


class Planner:
    def __init__(self, kb: KnowledgeBase, max_injected: int = MAX_INJECTED):
        self.kb = kb
        self.max_injected = max_injected

    def retrieve(self, task: str) -> list[Hit]:
        return self.kb.search(task, k=self.max_injected)

    def build_system_prompt(self, task: str) -> tuple[str, list[Hit]]:
        hits = self.retrieve(task)
        if not hits:
            return SYSTEM_PROMPT, []
        lines = [
            f"- [{h.entry.id}] {h.entry.title} "
            f"(score={h.score:.3f}, sim={