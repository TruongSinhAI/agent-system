```python
"""
knowledge_distiller.py

Automated post-task knowledge distiller.

Runs after every *successful* task (and, for parity with the pre-existing
failure reporter, after every failed task) and folds the raw task execution
into a canonical trajectory record that is upserted into the knowledge base.

Key property: records are deduplicated by a *semantic pattern hash*, so that
N similar tasks (e.g. 327 near-identical "export report and notify" runs)
collapse into a single reusable playbook row carrying aggregate statistics
rather than N redundant rows.

    {
      "pattern":       "<human readable canonical signature>",
      "pattern_hash":  "<semantic hash>",
      "steps":         ["tool_a", "tool_b", ...],
      "params":        {"<param_key>": "<canonicalised value>"},
      "success_count": 327,
      "failure_count": 4,
      "avg_latency":   1.842,
      "last_used":     "2024-05-17T09:12:44.512Z"
    }
"""

from __future__ import annotations

import hashlib
import json
import re
import time
import unicodedata
from dataclasses import dataclass, field
from threading import RLock
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

# ---------------------------------------------------------------------------
# Task outcome constants
# ---------------------------------------------------------------------------

SUCCESS = "SUCCESS"
FAILURE = "FAILURE"

# Statuses that are *not* real executions and must never be distilled.
_NON_TERMINAL = {"PENDING", "RUNNING", "RETRYING", "CANCELLED", "SKIPPED"}


# ---------------------------------------------------------------------------
# Semantic signature normalisation
# ---------------------------------------------------------------------------

# Tokens that carry no discriminating information for pattern matching:
# ids, timestamps, uuids, absolute paths, counts, versions, etc.
_NOISE_PATTERNS: Sequence[re.Pattern] = (
    re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I),
    re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b"),
    re.compile(r"\b\d{9,}\b"),                       # long numeric ids
    re.compile(r"\bv?\d+\.\d+(?:\.\d+)*\b"),          # versions
    re.compile(r"(?<=\s)\d+(?:\.\d+)?(?=\s|$)"),      # bare numbers
    re.compile(r"/(?:home|tmp|var|usr|opt)/[^\s'\"]+"),
    re.compile(r"\b[0-9a-f]{16,}\b", re.I),           # content hashes
)

# Param keys whose values are instance-specific and therefore excluded from
# the semantic hash (they still get stored on the record, non-hashably).
_VOLATILE_PARAM_KEYS = frozenset({
    "id", "ids", "uuid", "guid", "request_id", "trace_id", "span_id",
    "timestamp", "ts", "created_at", "updated_at", "run_id", "job_id",
    "correlation_id", "nonce", "etag", "path", "url", "filename",
})

_STOPWORDS = frozenset({
    "the", "a", "an", "to", "for", "of", "and", "or", "on", "in", "with",
    "please", "then", "and then", "my", "our", "this", "that",
})

_WORD_RE = re.compile(r"[a-z0-9]+")


def _strip_noise(text: str) -> str:
    """Remove instance-specific tokens (ids, timestamps, paths, numbers)."""
    for pattern in _NOISE_PATTERNS:
        text = pattern.sub(" ", text)
    return text


def normalise_signature(task_signature: str) -> str:
    """
    Canonicalise a free-form task signature into a stable, comparable form.

    - unicode NFKC fold
    - noise token removal (ids/timestamps/paths/numbers)
    - lowercasing + punctuation stripping
    - stopword removal
    - lexicographic sort of the surviving token set (order-insensitive)
    """
    text = unicodedata.normalize("NFKC", task_signature or "")
    text = _strip_noise(text).lower()
    text = re.sub(r"[^\w\s]+", " ", text)
    tokens = [t for t in _WORD_RE.findall(text) if t not in _STOPWORDS and len(t) > 1]
    return " ".join(sorted(set(tokens)))


def semantic_hash(normalised_signature: str) -> str:
    """
    Deterministic 16-char hex digest of a normalised task signature.

    This is the deduplication key: every task whose signature normalises to
    the same string collapses onto one knowledge-base row.
    """
    return hashlib.sha256(normalised_signature.encode("utf-8")).hexdigest()[:16]


def _canonicalise_value(value: Any) -> Any:
    """Make a parameter value comparable across runs."""
    if isinstance(value, str):
        return _strip_noise(value).strip()
    if isinstance(value, Mapping):
        return {k: _canonicalise_value(value[k]) for k in sorted(value, key=str)}
    if isinstance(value, (list, tuple, set)):
        return sorted((_canonicalise_value(v) for v in value), key=lambda v: json.dumps(v, default=str, sort_keys=True))
    return value


def canonical_params(params: Mapping[str, Any]) -> Dict[str, Any]:
    """Canonicalise params; volatile keys are kept but excluded from hashing."""
    out: Dict[str, Any] = {}
    for key in sorted(params or {}):
        out[str(key)] = _canonicalise_value(params[key])
    return out


def params_fingerprint(params: Mapping[str, Any]) -> str:
    """Hash of the non-volatile, canonicalised parameter subset."""
    stable = {k: v for k, v in (params or {}).items() if str(k).lower() not in _VOLATILE_PARAM_KEYS}
    blob = json.dumps(stable, default=str, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:12]


# ---------------------------------------------------------------------------
# Canonical trajectory record
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class TrajectoryRecord:
    """One observed execution, normalised into a comparable shape."""

    task_signature: str
    tool_sequence: List[str]
    params: Dict[str, Any]
    duration: float
    output_validation_result: str
    outcome: str = SUCCESS
    pattern_hash: str = ""
    params_hash: str = ""
    recorded_at: float = field(default_factory=time.time)

    @property
    def succeeded(self) -> bool:
        return self.outcome == SUCCESS and self.output_validation_result == "PASS"

    @classmethod
    def extract(
        cls,
        task: Any,
        result: Any,
        *,
        outcome: str = SUCCESS,
        recorded_at: Optional[float] = None,
    ) -> "TrajectoryRecord":
        """
        Extract (task_signature, tool_sequence, params, duration,
        output_validation_result) from a raw task/result pair.
        """
        signature = _first_present(task, "task_signature", "signature", "intent", "title", "name") or ""
        tools = _extract_tool_sequence(task, result)
        params = _extract_params(task, result)
        duration = _as_float(_first_present(task, result, "duration", "elapsed", "latency", "duration_ms"), default=0.0)
        validation = _extract_validation(result, outcome)

       