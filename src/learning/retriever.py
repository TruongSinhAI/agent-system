"""Knowledge-base retrieval (BM25 + intent-signature exact match) and prompt assembly.

Retrieval
---------
``retrieve(intent, top_k=3)`` scores every KB entry against a task prompt using
BM25 over the concatenation of the entry's tags and text, adds an exact-match
bonus when the entry's ``intent_signature`` matches the prompt's intent
signature, and returns the ranked entries with their ``id`` and a normalised
``confidence``.

Prompt building
---------------
``PromptBuilder`` appends a ``RELEVANT PRIOR KNOWLEDGE`` block holding the top-k
entries, each prefixed with its id, and requires the agent to cite the ids it
actually used in its final report.  The retrieved ids and the cited ids are
written to the task record as ``retrieved_kb_ids`` / ``cited_kb_ids``.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

# --------------------------------------------------------------------------- #
# BM25 tuning
# --------------------------------------------------------------------------- #

BM25_K1 = 1.5
BM25_B = 0.75
EXACT_INTENT_BONUS = 2.0
TOKEN_RE = re.compile(r"[a-z0-9]+")
STOPWORDS = frozenset(
    """a an and are as at be but by for from had has have how i if in into is it
    its of on or so that the their then there these they this to was we were what
    when which who will with you your""".split()
)


# --------------------------------------------------------------------------- #
# Tokenisation / BM25 index
# --------------------------------------------------------------------------- #


def tokenize(text: str) -> List[str]:
    """Lowercase, split on non-alphanumerics, drop stopwords."""
    return [t for t in TOKEN_RE.findall((text or "").lower()) if t not in STOPWORDS]


@dataclass
class KBEntry:
    id: str
    text: str = ""
    tags: Sequence[str] = field(default_factory=tuple)
    intent_signature: str = ""

    @property
    def searchable(self) -> str:
        return " ".join(list(self.tags) + [self.text])


class BM25Index:
    """Minimal Okapi BM25 index over pre-tokenised documents."""

    def __init__(self, docs: Sequence[Sequence[str]]):
        self.docs = [list(d) for d in docs]
        self.lengths = [len(d) or 1 for d in self.docs]
        self.avgdl = (sum(self.lengths) / len(self.docs)) if self.docs else 0.0
        self.tf: List[Counter] = [Counter(d) for d in self.docs]
        self.df: Counter = Counter()
        for tf in self.tf:
            for term in tf:
                self.df[term] += 1
        self.n = len(self.docs)

    def _idf(self, term: str) -> float:
        df = self.df.get(term, 0)
        return math.log(1.0 + (self.n - df + 0.5) / (df + 0.5))

    def score(self, query: Sequence[str], doc_index: int) -> float:
        tf = self.tf[doc_index]
        dl = self.lengths[doc_index]
        avgdl = self.avgdl or 1.0
        total = 0.0
        for term in query:
            f = tf.get(term, 0)
            if not f:
                continue
            total += self._idf(term) * (f * (BM25_K1 + 1.0)) / (
                f + BM25_K1 * (1.0 - BM25_B + BM25_B * dl / avgdl)
            )
        return total


# --------------------------------------------------------------------------- #
# Retrieval
# --------------------------------------------------------------------------- #


@dataclass
class RetrievedEntry:
    id: str
    confidence: float
    score: float
    text: str = ""
    intent_signature: str = ""


def _normalize_intent(signature: str) -> str:
    return " ".join(tokenize(signature)) if signature else ""


def retrieve(
    intent: str,
    top_k: int = 3,
    entries: Optional[Sequence[KBEntry]] = None,
    kb: Optional[Sequence[KBEntry]] = None,
) -> List[RetrievedEntry]:
    """Score KB entries against ``intent`` and return the ranked top-k.

    Scoring is BM25 over ``tags + text`` plus a fixed bonus when the entry's
    ``intent_signature`` matches the intent signature of the prompt exactly.
    ``confidence`` is a 0..1 squash of the raw score so callers can threshold it.
    """
    pool: Sequence[KBEntry] = list(entries if entries is not None else (kb or []))
    if not pool or top_k <= 0:
        return []

    query = tokenize(intent)
    index = BM25Index([tokenize(e.searchable) for e in pool])
    intent_key = _normalize_intent(intent)

    scored: List[RetrievedEntry] = []
    for i, entry in enumerate(pool):
        raw = index.score(query, i)
        exact = bool(intent_key) and _normalize_intent(
            entry.intent_signature
        ) == intent_key
        if exact:
            raw += EXACT_INTENT_BONUS
        scored.append(
            RetrievedEntry(
                id=entry.id,
                score=raw,
                confidence=raw / (raw + 1.0) if raw > 0 else 0.0,
                text=entry.text,
                intent_signature=entry.intent_signature,
            )
        )

    scored.sort(key=lambda r: (-r.score, r.id))
    return scored[:top_k]


# --------------------------------------------------------------------------- #
# Prompt building
# --------------------------------------------------------------------------- #

RELEVANT_PRIOR_KNOWLEDGE_HEADER = "RELEVANT PRIOR KNOWLEDGE"
CITATION_INSTRUCTION = (
    "Cite the ids of every entry above that you actually used in your final "
    "report, as a comma-separated line of the form: CITED: <id>, <id>. "
    "If none were used, write: CITED: none."
)


class PromptBuilder:
    """Assembles the task prompt and records retrieval/citation provenance."""

    def __init__(
        self,
        kb: Sequence[KBEntry] = (),
        top_k: int = 3,
        task_record: Optional[Mapping[str, Any]] = None,
    ):
        self.kb = list(kb)
        self.top_k = top_k
        self.task_record = task_record if task_record is not None else {}

    # -- retrieval -------------------------------------------------------- #

    def retrieve(self, intent: str, top_k: Optional[int] = None) -> List[RetrievedEntry]:
        return retrieve(intent, top_k if top_k is not None else self.top_k, entries=self.kb)

    # -- prompt ----------------------------------------------------------- #

    def build(self, prompt: str, intent: Optional[str] = None) -> str:
        hits = self.retrieve(intent if intent is not None else prompt)
        block = self._prior_knowledge