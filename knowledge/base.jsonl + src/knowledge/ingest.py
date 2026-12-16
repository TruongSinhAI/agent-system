"""Knowledge base ingest pipeline.

Auto-captures one JSONL record per successful task into ``knowledge/base.jsonl``
and exposes retrieval helpers that inject a ``PRIOR EXECUTIONS`` block into the
system prompt.

Record schema (one JSON object per line)::

    {
      "task_id": str,
      "ts": str,                     # ISO-8601 UTC
      "task_type": str,
      "prompt_hash": str,            # sha256(prompt)[:16]
      "tools_used": [str, ...],
      "duration_ms": int,
      "tokens_in": int,
      "tokens_out": int,
      "cost_usd": float,
      "output_schema": dict,
      "resolved_ambiguities": [str, ...]
    }
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

# --------------------------------------------------------------------------- #
# Paths and constants
# --------------------------------------------------------------------------- #

REPO_ROOT = Path(__file__).resolve().parents[2]
KB_PATH = Path(os.environ.get("KB_PATH", REPO_ROOT / "knowledge" / "base.jsonl"))
TASK_LOG_DIR = Path(os.environ.get("TASK_LOG_DIR", REPO_ROOT / "logs" / "tasks"))
BACKFILL_DAYS = int(os.environ.get("BACKFILL_DAYS", "30"))
EMBED_DIM = int(os.environ.get("KB_EMBED_DIM", "384"))

RECORD_FIELDS: Sequence[str] = (
    "task_id",
    "ts",
    "task_type",
    "prompt_hash",
    "tools_used",
    "duration_ms",
    "tokens_in",
    "tokens_out",
    "cost_usd",
    "output_schema",
    "resolved_ambiguities",
)

PRIOR_BLOCK_HEADER = "PRIOR EXECUTIONS"

# --------------------------------------------------------------------------- #
# Embeddings
# --------------------------------------------------------------------------- #


@dataclass
class Embedder:
    """Deterministic hashed bag-of-ngrams embedder.

    Swappable: set ``KB_EMBED_FN`` to a callable ``str -> list[float]`` to use a
    real model without touching call sites.
    """

    dim: int = EMBED_DIM

    def __post_init__(self) -> None:
        self._fn: Optional[Callable[[str], List[float]]] = None
        env_fn = os.environ.get("KB_EMBED_FN")
        if env_fn:
            module_name, _, attr = env_fn.partition(":")
            import importlib

            mod = importlib.import_module(module_name)
            self._fn = getattr(mod, attr)

    def __call__(self, text: str) -> List[float]:
        if self._fn is not None:
            return self._fn(text)
        return self._hashed(text)

    def _hashed(self, text: str) -> List[float]:
        vec = [0.0] * self.dim
        tokens = re.findall(r"[a-z0-9]+", text.lower())
        grams = list(tokens) + [
            f"{tokens[i]}_{tokens[i + 1]}" for i in range(len(tokens) - 1)
        ]
        for gram in grams:
            digest = hashlib.sha256(gram.encode("utf-8")).digest()
            idx = int.from_bytes(digest[:4], "big") % self.dim
            sign = 1.0 if digest[4] & 1 else -1.0
            vec[idx] += sign
        norm = math.sqrt(sum(v * v for v in vec)) or 1.0
        return [v / norm for v in vec]


_EMBEDDER = Embedder()


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


# --------------------------------------------------------------------------- #
# Record helpers
# --------------------------------------------------------------------------- #


def prompt_hash(prompt: str) -> str:
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16]


def _normalize(record: Mapping[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for key in RECORD_FIELDS:
        if key not in record:
            raise KeyError(f"missing required field {key!r}")
    out["task_id"] = str(record["task_id"])
    ts = record["ts"]
    out["ts"] = ts if isinstance(ts, str) else _iso(ts)
    out["task_type"] = str(record["task_type"])
    out["prompt_hash"] = str(record["prompt_hash"])
    out["tools_used"] = [str(t) for t in (record["tools_used"] or [])]
    out["duration_ms"] = int(record["duration_ms"])
    out["tokens_in"] = int(record["tokens_in"])
    out["tokens_out"] = int(record["tokens_out"])
    out["cost_usd"] = float(record["cost_usd"])
    out["output_schema"] = record["output_schema"] or {}
    out["resolved_ambiguities"] = [
        str(a) for a in (record["resolved_ambiguities"] or [])
    ]
    return out


def _iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _ensure_parent(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)


# --------------------------------------------------------------------------- #
# append_record
# --------------------------------------------------------------------------- #


def append_record(
    record: Mapping[str, Any],
    *,
    path: Path = KB_PATH,
    dedupe: bool = False,
) -> Dict[str, Any]:
    """Append one normalized task record to the JSONL knowledge base.

    Called after every successful task. When ``dedupe`` is true an existing
    record with the same ``prompt_hash`` is overwritten in place instead of
    being appended.
    """
    norm = _normalize(record)
    _ensure_parent(path)

    if dedupe:
        lines = _read_lines(path)
        kept = [ln for ln in lines if _safe_hash(ln) != norm["prompt_hash"]]
        kept.append(json.dumps(norm, sort_keys=True, ensure_ascii=False))
        _atomic_write(path, kept)
        return norm

    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(norm, sort_keys=True, ensure_ascii=False) + "\n")
    return norm


def capture_success(
    *,
    task_id: str,
    task_type: str,
    prompt: str,
    tools_used: Iterable[str],
    duration_ms: int,
    tokens_in: int,
    tokens_out: int,
    cost_usd: float,
    output_schema: Optional[Mapping[str, Any]] = None,
    resolved_ambiguities: Iterable[str] = (),
    ts: Optional[datetime] = None,
    path: Path = KB_PATH,
) -> Dict[str, Any]:
    """Convenience wrapper used by the task runner on success."""
    return append_record(
        {
            "task_id": task_id,
            "ts": ts or datetime.now(timezone.utc),
            "task_type": task_type,
            "prompt_hash": prompt_hash(prompt),
            "tools_used": list(tools_used),
            "duration_ms": duration_ms,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "cost_usd": cost_usd,
            "output_schema": dict(output_schema or {}),
            "resolved_ambiguities": list(resolved