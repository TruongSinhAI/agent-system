"""Nightly success-mining job for the agent knowledge base.

The KB used to be bootstrapped from failures (post-mortems).  That left it empty
on day one and biased towards "what not to do".  This module inverts the source:
every *completed* task is treated as a candidate success, mined for a reusable
recipe, and auto-drafted into the KB.

Pipeline (run nightly):

    1. normalize each completed task into a signature
       ``{task_type, normalized_intent_embedding, tool_sequence, key_params}``
    2. cluster signatures with HDBSCAN over the intent embeddings
    3. for clusters with >= 5 occurrences and high verified confidence,
       auto-draft a KB entry containing
         - the winning tool sequence
         - the exact prompt template
         - resolved parameters
         - a ``reusable_from`` provenance link to the source task ids
    4. write drafts to ``knowledge/drafts/`` carrying ``confidence`` and
       ``occurrence_count``; promotion is a single ``kb approve <id>``

Clusters are seeded so the KB is non-empty on day one: the top ``SEED_TOP_N``
clusters (default 20) are always drafted, even when the verified-confidence bar
is only marginally met, and are marked ``seeded: true``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

KB_ROOT = Path("knowledge")
DRAFTS_DIR = KB_ROOT / "drafts"
LIVE_DIR = KB_ROOT / "live"
DRAFT_INDEX = DRAFTS_DIR / "index.json"
LIVE_INDEX = LIVE_DIR / "index.json"

MIN_CLUSTER_OCCURRENCES = 5
MIN_VERIFIED_CONFIDENCE = 0.80
SEED_TOP_N = 20
SEED_MIN_VERIFIED_CONFIDENCE = 0.55

MIN_EMBEDDING_DIM = 8
HDBSCAN_PARAMS = {
    "min_cluster_size": MIN_CLUSTER_OCCURRENCES,
    "min_samples": 2,
    "metric": "cosine",
    "cluster_selection_epsilon": 0.05,
    "allow_single_cluster": False,
}

# Telemetry-only / no-op tools that should never appear in a winning sequence.
NON_STRATEGIC_TOOLS = frozenset(
    {"telemetry.flush", "trace.span", "cache.peek", "clock.now", "log.debug"}
)

# Tool aliases that mean the same thing; collapsed to the canonical name.
TOOL_ALIASES = {
    "web.search": "search.web",
    "search_web": "search.web",
    "browser.fetch": "fetch.url",
    "http.get": "fetch.url",
    "fs.read": "file.read",
    "file.open": "file.read",
    "shell.exec": "exec.shell",
    "bash": "exec.shell",
    "llm.summarize": "llm.complete",
    "model.generate": "llm.complete",
}

# Params that materially change the outcome and therefore belong in the
# signature.  Everything else is noise that would fragment the clusters.
KEY_PARAM_ALLOWLIST = (
    "target_schema",
    "output_format",
    "language",
    "retrieval_top_k",
    "chunk_size",
    "citation_required",
    "sandbox",
    "runtime_version",
    "auth_scope",
    "max_steps",
)

# Normalised params whose values are hashed rather than stored verbatim.
SENSITIVE_KEY_PARAMS = frozenset({"auth_scope"})

_STOPWORDS = frozenset(
    """a an the and or but if then than that this these those for from with
    without into onto of on in at to by as is are was were be been being do
    does did please me my i we our you your it its please help want need
    could would should can will shall just very really actually kind sort
    """.split()
)

_TOKEN_RE = re.compile(r"[a-z0-9]+(?:[-_][a-z0-9]+)*")
_WS_RE = re.compile(r"\s+")


# --------------------------------------------------------------------------- #
# Utilities
# --------------------------------------------------------------------------- #


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _sha1(*parts: str) -> str:
    h = hashlib.sha1()
    for part in parts:
        h.update(part.encode("utf-8"))
        h.update(b"\x1f")
    return h.hexdigest()[:16]


def _read_json(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:  # pragma: no cover - defensive
        raise SystemExit(f"corrupt JSON at {path}: {exc}") from exc


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def _mode(values: Sequence[Any]) -> Any:
    """Deterministic mode: most common, ties broken by lexicographic repr."""
    if not values:
        return None
    counts = Counter(json.dumps(v, sort_keys=True, default=str) for v in values)
    best = max(counts.items(), key=lambda kv: (kv[1], [-ord(c) for c in kv[0]]))
    return json.loads(best[0])


def cosine(a: Sequence[float],