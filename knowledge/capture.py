"""Automatic post-task reflection hook.

After each task completes, ``capture(task_result)`` extracts

  (a) any error -> resolution pair,
  (b) any user correction or preference stated in the task,
  (c) any repeated tool/argument pattern seen >= 3 times,

and writes them as ``KnowledgeStore`` entries whose category is one of
``{fact, preference, procedure, fix}``.  Entries are deduplicated by a
normalized key; on collision the existing entry's confidence is
incremented instead of inserting a duplicate.

The hook is wired into the task runner's completion path and is a no-op
unless ``KNOWLEDGE_CAPTURE=1`` is set in the environment.
"""

from __future__ import annotations

import os
import re
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

CATEGORIES = frozenset({"fact", "preference", "procedure", "fix"})

ENV_FLAG = "KNOWLEDGE_CAPTURE"
REPEAT_THRESHOLD = 3

_ERROR_RE = re.compile(
    r"(?P<kind>\w*Error|Traceback|Exception|FAILED?|failed to)\b[:\s]*(?P<msg>[^\n]*)",
    re.IGNORECASE,
)
_RESOLUTION_RE = re.compile(
    r"(?:fixed|resolved|solved|workaround|by changing|by using|after)\b[:\s]*(?P<msg>[^\n]*)",
    re.IGNORECASE,
)
_CORRECTION_RE = re.compile(
    r"(?:actually|no,|instead|you should|don't|do not|correct that|that's wrong|"
    r"i meant|preferred?|i (?:like|want|prefer))\b",
    re.IGNORECASE,
)
_PREFERENCE_RE = re.compile(
    r"(?:i (?:prefer|like|want|always|never)|please always|from now on|"
    r"my (?:style|convention) is)\b[:\s]*(?P<msg>[^\n]*)",
    re.IGNORECASE,
)

_WHITESPACE_RE = re.compile(r"\s+")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_STOPWORDS = frozenset(
    {"the", "a", "an", "to", "of", "and", "or", "is", "it", "in", "on", "for", "with"}
)


def _normalize(text: str) -> str:
    """Lowercase, collapse whitespace, strip punctuation and stopwords."""
    text = _WHITESPACE_RE.sub(" ", (text or "").strip().lower())
    text = _NON_ALNUM_RE.sub(" ", text)
    return " ".join(w for w in text.split() if w and w not in _STOPWORDS)


def make_key(category: str, text: str) -> str:
    """Deterministic deduplication key for a candidate entry."""
    return f"{category}:{_normalize(text)}"


@dataclass
class KnowledgeEntry:
    key: str
    category: str
    text: str
    confidence: float = 1.0
    hits: int = 1
    source: str = ""
    meta: Dict[str, Any] = field(default_factory=dict)


class KnowledgeStore:
    """Thread-safe, in-memory knowledge store with upsert semantics."""

    def __init__(self, confidence_step: float = 0.25) -> None:
        self._entries: Dict[str, KnowledgeEntry] = {}
        self._lock = threading.RLock()
        self.confidence_step = confidence_step

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def __contains__(self, key: str) -> bool:
        with self._lock:
            return key in self._entries

    def upsert(self, entry: KnowledgeEntry) -> Tuple[KnowledgeEntry, bool]:
        """Insert ``entry`` or, on key collision, bump its confidence.

        Returns ``(entry, created)`` where ``created`` is False when an
        existing entry was updated instead.
        """
        if entry.category not in CATEGORIES:
            raise ValueError(f"invalid category {entry.category!r}")
        with self._lock:
            existing = self._entries.get(entry.key)
            if existing is None:
                self._entries[entry.key] = entry
                return entry, True
            existing.hits += 1
            existing.confidence = min(1.0, existing.confidence + self.confidence_step)
            if entry.source and entry.source not in existing.source:
                existing.source = f"{existing.source},{entry.source}"
            return existing, False

    def get(self, key: str) -> Optional[KnowledgeEntry]:
        with self._lock:
            return self._entries.get(key)

    def all(self) -> List[KnowledgeEntry]:
        with self._lock:
            return sorted(self._entries.values(), key=lambda e: -e.confidence)

    def query(self, text: str, limit: int = 5) -> List[KnowledgeEntry]:
        needle = _normalize(text)
        if not needle:
            return []
        terms = set(needle.split())
        scored: List[Tuple[int, KnowledgeEntry]] = []
        with self._lock:
            for entry in self._entries.values():
                overlap = terms & set(_normalize(entry.text).split())
                if overlap:
                    scored.append((len(overlap) * entry.confidence, entry))
        scored.sort(key=lambda pair: -pair[0])
        return [entry for _, entry in scored[:limit]]


# --------------------------------------------------------------------------
# extraction
# --------------------------------------------------------------------------

@dataclass
class Candidate:
    category: str
    text: str
    source: str = ""
    meta: Dict[str, Any] = field(default_factory=dict)


def extract_error_resolutions(task_result: Any) -> List[Candidate]:
    """(a) error -> resolution pairs found in the task transcript/output."""
    out: List[Candidate] = []
    for line in _iter_lines(task_result):
        err = _ERROR_RE.search(line)
        if not err:
            continue
        res = _RESOLUTION_RE.search(line)
        if not res:
            continue
        out.append(
            Candidate(
                category="fix",
                text=f"{err.group('kind').strip()}: {err.group('msg').strip()} -> "
                     f"{res.group('msg').strip()}",
                source="error_resolution",
            )
        )
    return out


def extract_corrections_and_preferences(task_result: Any) -> List[Candidate]:
    """(b) user corrections / stated preferences."""
    out: List[Candidate] = []
    for line, speaker in _iter_lines(task_result, with_speaker=True):
        if speaker and speaker != "user" and not _PREFERENCE_RE.search(line):
            continue
        pref = _PREFERENCE_RE.search(line)
        if pref:
            out.append(
                Candidate(
                    category="preference",
                    text=(pref.group("msg") or line).strip(),
                    source="user_preference",
                )
            )
        elif _CORRECTION_RE.search(line):
            out.append(
                Candidate(category="fact", text=line.strip(), source="user_correction")
            )
    return out


def extract_repeated_patterns(
    task_result: Any, threshold: int = REPEAT_THRESHOLD
) -> List[Candidate]:
    """(c) tool/argument patterns observed >= ``threshold`` times."""
    counts: Dict[str, int] = {}
    examples: Dict[str, str] = {}
    for call in _iter_tool_calls(task_result):
        key = _normalize(f"{call.get('tool', '')} {call.get('args', '')}")
        if not key:
            continue
        counts[key] = counts.get(key, 0) + 1
        examples.setdefault(key, str(call))
    return [
        Candidate(
            category="procedure",
            text=examples[key],
            source="repeated_pattern",
            meta={"count": n, "normalized_key": key},
        )
        for key, n in counts.items()
        if n >= threshold
    ]


def extract_candidates(task_result: Any, threshold: int = REPEAT_THRESHOLD) -> List[Candidate]:
    cands: List[Candidate] = []
    cands += extract_error_resolutions(task_result)
    cands += extract_corrections_and_preferences(task_result)
    cands += extract_repeated_patterns(task_result, threshold)
    return cands


# --------------------------------------------------------------------------
# capture
# --------------------------------------------------------------------------

DEFAULT_STORE = KnowledgeStore()


def capture(
    task_result: Any,
    store: