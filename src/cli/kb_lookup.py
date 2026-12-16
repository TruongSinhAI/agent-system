```python
#!/usr/bin/env python3
"""kb — local knowledge-base CLI for the task dispatcher.

Commands
--------
kb lookup <task_text> [--top-k N] [--json]
    Embed/normalize <task_text>, retrieve the N nearest prior tasks from
    knowledge/base.jsonl, and print:
      * matched pattern
      * tools used
      * median duration
      * a copy-pasteable "prior approach" block
    The retrieval result is also what the dispatcher pre-loads into a prompt
    as the 'PRIOR SIMILAR TASKS' section (see `prior_similar_tasks_block`).

kb stats [--json]
    Print entry count, top-10 task types, and p50/p95 duration per type.

kb append
    Read one JSON entry from stdin and append it to knowledge/base.jsonl.

Data file: knowledge/base.jsonl — one JSON object per line:
    {"id": str, "task_text": str, "pattern": str, "task_type": str,
     "tools": [str], "duration_s": float, "approach": [str],
     "embedding": [float], "ts": str}
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

KB_PATH = Path(os.environ.get("KB_PATH", "knowledge/base.jsonl"))
DEFAULT_TOP_K = 3
HASH_DIM = 256


# --------------------------------------------------------------------------
# normalization / embedding
# --------------------------------------------------------------------------

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_STOP = {
    "the", "a", "an", "and", "or", "to", "of", "for", "on", "in", "is",
    "it", "with", "please", "me", "my", "i", "we", "you", "that", "this",
}


def normalize(text: str) -> str:
    """Lowercase, strip punctuation, drop stop words, collapse whitespace."""
    text = text.lower().replace("\r", " ").replace("\n", " ")
    tokens = [t for t in _TOKEN_RE.findall(text) if t not in _STOP]
    return " ".join(tokens)


def embed(text: str, dim: int = HASH_DIM) -> List[float]:
    """Deterministic hashing embedding (bag-of-tokens, l2-normalized)."""
    vec = [0.0] * dim
    for tok in normalize(text).split():
        h = int(hashlib.blake2b(tok.encode(), digest_size=8).hexdigest(), 16)
        vec[h % dim] += 1.0
    norm = math.sqrt(sum(v * v for v in vec))
    if norm > 0:
        vec = [v / norm for v in vec]
    return vec


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b:
        return 0.0
    n = min(len(a), len(b))
    dot = sum(a[i] * b[i] for i in range(n))
    na = math.sqrt(sum(x * x for x in a[:n]))
    nb = math.sqrt(sum(x * x for x in b[:n]))
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)


# --------------------------------------------------------------------------
# storage
# --------------------------------------------------------------------------

def load_entries(path: Path = KB_PATH) -> List[dict]:
    if not path.exists():
        return []
    entries: List[dict] = []
    with path.open("r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError as exc:
                print(f"kb: skipping malformed line {lineno}: {exc}", file=sys.stderr)
    return entries


def append_entry(entry: dict, path: Path = KB_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if "embedding" not in entry:
        entry["embedding"] = embed(entry.get("task_text", ""))
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n")


# --------------------------------------------------------------------------
# retrieval
# --------------------------------------------------------------------------

def retrieve(task_text: str, top_k: int = DEFAULT_TOP_K,
             path: Path = KB_PATH) -> List[Tuple[float, dict]]:
    """Return up to top_k (score, entry) pairs, best first."""
    q = embed(task_text)
    scored = [(cosine(q, e.get("embedding") or embed(e.get("task_text", ""))), e)
              for e in load_entries(path)]
    scored.sort(key=lambda pair: (-pair[0], pair[1].get("id", "")))
    return scored[:max(0, top_k)]


# --------------------------------------------------------------------------
# statistics
# --------------------------------------------------------------------------

def percentile(values: Sequence[float], p: float) -> float:
    if not values:
        return 0.0
    xs = sorted(values)
    if len(xs) == 1:
        return float(xs[0])
    k = (len(xs) - 1) * (p / 100.0)
    lo, hi = math.floor(k), math.ceil(k)
    if lo == hi:
        return float(xs[int(k)])
    return float(xs[lo] + (xs[hi] - xs[lo]) * (k - lo))


def median(values: Sequence[float]) -> float:
    return percentile(values, 50)


def type_stats(entries: Iterable[dict]) -> Dict[str, dict]:
    buckets: Dict[str, List[float]] = {}
    for e in entries:
        t = e.get("task_type") or e.get("pattern") or "unknown"
        d = e.get("duration_s")
        if isinstance(d, (int, float)):
            buckets.setdefault(t, []).append(float(d))
    return {
        t: {
            "count": len(v),
            "p50_s": round(median(v), 3),
            "p95_s": round(percentile(v, 95), 3),
        }
        for t, v in buckets.items()
    }


# --------------------------------------------------------------------------
# rendering
# --------------------------------------------------------------------------

def prior_approach_block(entry: dict) -> str:
    steps = entry.get("approach") or []
    body = "\n".join(f"  {i}. {s}" for i, s in enumerate(steps, 1)) or "  (no steps recorded)"
    tools = ", ".join(entry.get("tools") or []) or "(none recorded)"
    dur = entry.get("duration_s")
    dur_s = f"{dur:.1f}s" if isinstance(dur, (int, float)) else "n/a"
    return (
        "PRIOR APPROACH (copy-paste):\n"
        f"  pattern : {entry.get('pattern', 'unknown')}\n"
        f"  tools   : {tools}\n"
        f"  duration: {dur_s} (median)\n"
        f"  steps:\n{body}"
    )


def lookup_report(task_text: str, top_k: int = DEFAULT_TOP_K,
                  path: Path = KB_PATH) -> str:
    hits = retrieve(task_text, top_k, path)
    if not hits:
        return f"kb lookup: no entries in {path} — nothing to match."
    out = [f"kb lookup {task_text!r} — top {len(hits)} of {top_k}"]
    for rank, (score, e) in enumerate(hits, 1):
        out.append("")
        out.append(f"[{rank}] score={score:.3f} id={e.get('id', '?')}")
        out.append(f"    matched pattern : {e.get('pattern', 'unknown')}")
        out.append(f"    tools used      : {', '.join(e.get('tools') or []) or '(none)'}")
        out.append(f"    median duration : "
                   f"{median([e['duration_s']]) if isinstance(e.get('duration_s'), (int, float)) else 0:.1f}s")
        out.append(prior_approach_block(e))
    return "\n".join(out)


def prior_similar_tasks_block(task_text