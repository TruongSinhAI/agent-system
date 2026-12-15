```python
#!/usr/bin/env python3
"""kb — knowledge-base CLI.

Adds `kb distill`: scans the last N successful task traces, groups them by
normalized task signature (template with variable slots stripped: entity
names, IDs, timestamps, paths), and for any signature occurring >= 3 times
emits a candidate knowledge entry containing the signature, the winning
tool/param sequence, mean latency, mean token cost, and the prompt fragment
that worked.

Entries are written to kb/entries/*.json with status='candidate' and are
promoted to 'accepted' either automatically after 2 consecutive
re-confirmations or manually via `kb accept <id>`.

Also registers the nightly cron job (see scheduler/jobs.py entry at the
bottom of this file).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import statistics
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

KB_ROOT = Path(os.environ.get("KB_ROOT", "kb"))
TRACES_DIR = KB_ROOT / "traces"
ENTRIES_DIR = KB_ROOT / "entries"

DEFAULT_WINDOW = 200          # N: how many recent successful traces to scan
MIN_OCCURRENCES = 3           # signature must occur >= 3 times
AUTO_ACCEPT_CONFIRMATIONS = 2  # consecutive re-confirmations before auto-accept

# --------------------------------------------------------------------------
# Signature normalization
# --------------------------------------------------------------------------

_TIMESTAMP_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?"
    r"|\d{2}/\d{2}/\d{4}[: ]\d{2}:\d{2}(?::\d{2})?"
    r"|\b\d{9,13}\b"  # epoch millis / seconds
)
_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_HEXID_RE = re.compile(r"\b(?:0x)?[0-9a-fA-F]{12,}\b")
_PATH_RE = re.compile(
    r"(?:~|/)?(?:[\w.\-+]+/)+[\w.\-+]*"          # unix-ish paths
    r"|\b[A-Za-z]:\\(?:[\w.\-+]+\\)+[\w.\-+]*"   # windows paths
)
_URL_RE = re.compile(r"\b[a-z][a-z0-9+.\-]*://\S+", re.IGNORECASE)
_QUOTED_RE = re.compile(r"(?<!\w)[\"'“”‘’]([^\"'“”‘’]{2,80})[\"'“”‘’]")
_NUM_RE = re.compile(r"\b\d+(?:\.\d+)?\b")
_ID_KEY_RE = re.compile(
    r"\b(?:id|uuid|uid|pk|sid|ref|sha|commit|trace|run|job|ticket)\b"
    r"\s*[=:]\s*\S+",
    re.IGNORECASE,
)
_EMAIL_RE = re.compile(r"\b[\w.+\-]+@[\w.\-]+\.\w{2,}\b")

# Words that are structural, never treated as entity names.
_STOPWORDS = frozenset(
    """the a an of to in for on with and or from by at as is are was were be
    it its this that these those please now then than so such into over under
    get set run use used using make made do does done all any each every""".split()
)


def normalize_signature(text: str) -> str:
    """Strip variable slots (entities, IDs, timestamps, paths) from `text`."""
    if not text:
        return ""
    s = text.strip()
    s = _TIMESTAMP_RE.sub("<TS>", s)
    s = _UUID_RE.sub("<ID>", s)
    s = _HEXID_RE.sub("<ID>", s)
    s = _EMAIL_RE.sub("<ENTITY>", s)
    s = _URL_RE.sub("<URL>", s)
    s = _PATH_RE.sub("<PATH>", s)
    s = _ID_KEY_RE.sub(lambda m: m.group(0).split("=")[0].split(":")[0].strip() + "=<ID>", s)
    s = _QUOTED_RE.sub(lambda m: "<ENTITY>" if m.group(1).lower() not in _STOPWORDS else m.group(0), s)
    s = _NUM_RE.sub("<N>", s)
    s = re.sub(r"\s+", " ", s)
    return s.strip().lower()


def signature_id(signature: str) -> str:
    return hashlib.sha1(signature.encode("utf-8")).hexdigest()[:12]


# --------------------------------------------------------------------------
# Trace loading
# --------------------------------------------------------------------------

def load_traces(window: int) -> List[Dict[str, Any]]:
    """Load the last `window` successful task traces, newest first."""
    if not TRACES_DIR.exists():
        return []
    traces: List[Dict[str, Any]] = []
    for path in sorted(TRACES_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            with path.open("r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, json.JSONDecodeError):
            continue
        if data.get("status") != "success":
            continue
        data.setdefault("_path", str(path))
        traces.append(data)
        if len(traces) >= window:
            break
    return traces


def trace_signature(trace: Dict[str, Any]) -> str:
    raw = trace.get("task") or trace.get("prompt") or trace.get("signature") or ""
    return normalize_signature(str(raw))


def winning_tool_sequence(trace: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Winning tool/param sequence for a trace (lowest-cost successful plan)."""
    steps = trace.get("steps") or trace.get("tool_calls") or []
    normalized = []
    for step in steps:
        normalized.append(
            {
                "tool": step.get("tool"),
                "params": {
                    k: ("<SLOT>" if isinstance(v, str) and v else v)
                    for k, v in sorted((step.get("params") or {}).items())
                },
            }
        )
    return normalized


def prompt_fragment(trace: Dict[str, Any]) -> str:
    frag = trace.get("prompt_fragment") or trace.get("prompt