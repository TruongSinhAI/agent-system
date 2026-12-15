"""kb.py — knowledge-base learning hook + CLI.

Post-task learning:
  * a fire-and-forget hook runs after every completed task
  * hard budget of 200 ms; failures are swallowed and never block the caller
  * pattern_signature = sha256(task_type + sorted(tool_sequence) + normalized_params)
  * existing signature  -> upsert (hit_count += 1, last_used = now,
                           confidence = min(1, hit_count / 10))
  * new signature       -> emit entry with status='candidate'
  * candidates need 3 hits to auto-promote to 'active'

CLI:
  kb promote <id>
  kb reject <id> --reason <text>
  kb list --status candidate --sort hits
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

# --------------------------------------------------------------------------
# constants
# --------------------------------------------------------------------------

DEFAULT_KB_PATH = os.environ.get("KB_PATH", str(Path.home() / ".kb" / "kb.json"))

HOOK_BUDGET_MS = 200            # hard wall-clock budget for the hook
HITS_TO_PROMOTE = 3             # candidate -> active threshold
CONFIDENCE_DIVISOR = 10         # confidence = min(1, hit_count / 10)

STATUS_CANDIDATE = "candidate"
STATUS_ACTIVE = "active"
STATUS_REJECTED = "rejected"

TERMINAL_STATUSES = frozenset({STATUS_ACTIVE, STATUS_REJECTED})


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


# --------------------------------------------------------------------------
# signature computation
# --------------------------------------------------------------------------

def normalize_params(params: Any) -> Any:
    """Recursively normalize params so that equivalent calls hash equal.

    * dict keys are lower-cased and sorted
    * None / empty-string / empty-container values are dropped
    * numbers are canonicalised through repr(float)
    * sequences are converted to lists (order preserved)
    """
    if params is None:
        return {}
    if isinstance(params, dict):
        out: Dict[str, Any] = {}
        for k in sorted(params, key=lambda x: str(x).lower()):
            v = params[k]
            if v is None or v == "" or v == [] or v == {}:
                continue
            out[str(k).lower()] = normalize_params(v)
        return out
    if isinstance(params, (list, tuple, set)):
        items = list(params)
        if isinstance(params, set):
            items = sorted(items, key=repr)
        return [normalize_params(i) for i in items]
    if isinstance(params, bool):
        return params
    if isinstance(params, (int, float)):
        return repr(float(params))
    if isinstance(params, str):
        s = " ".join(params.split())
        return s.lower()
    return repr(params)


def pattern_signature(task_type: str, tool_sequence: Sequence[str], params: Any) -> str:
    """hash(task_type + sorted(tool_sequence) + normalized_params)."""
    payload = {
        "task_type": (task_type or "").strip().lower(),
        "tools": sorted(t.strip() for t in (tool_sequence or []) if t),
        "params": normalize_params(params),
    }
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


# --------------------------------------------------------------------------
# storage
# --------------------------------------------------------------------------

@dataclass
class KBEntry:
    id: str
    pattern_signature: str
    task_type: str
    tool_sequence: List[str]
    params: Dict[str, Any]
    status: str = STATUS_CANDIDATE
    hit_count: int = 1
    confidence: float = 0.1
    created_at: str = field(default_factory=_now)
    last_used: str = field(default_factory=_now)
    promoted_at: Optional[str] = None
    rejected_at: Optional[str] = None
    reject_reason: Optional[str] = None
    notes: str = ""

    def touch(self) -> "KBEntry":
        self.hit_count += 1
        self.last_used = _now()
        self.confidence = min(1.0, self.hit_count / CONFIDENCE_DIVISOR)
        if self.status == STATUS_CANDIDATE and self.hit_count >= HITS_TO_PROMOTE:
            self.status = STATUS_ACTIVE
            self.promoted_at = _now()
        return self


class KBStore:
    """Tiny JSON-file backed store. Thread-safe via a re-entrant lock."""

    def __init__(self, path: str = DEFAULT_KB_PATH) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._entries: Dict[str, KBEntry] = {}
        self._by_sig: Dict[str, str] = {}
        self._load()

    # -- persistence -------------------------------------------------------
    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        for rec in raw.get("entries", []):
            try:
                e = KBEntry(**rec)
            except TypeError:
                continue
            self._entries[e.id] = e
            self._by_sig.setdefault(e.pattern_signature, e.id)

    def _flush(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({"entries": [asdict(e) for e in self._entries.values()]}, indent=2),
            encoding="utf-8",
        )
        tmp.replace(self.path)

    # -- queries ------------------------------------------------------------
    def get_by_signature(self, sig: str) -> Optional[KBEntry]:
        with self._lock:
            eid = self._by_sig.get(sig)
            return self._entries.get(eid) if eid else None

    def get(self, entry_id: str) -> Optional[KBEntry]:
        with self._lock:
            return self._entries.get(entry_id)

    def list(self, status: Optional[str] = None, sort: str = "recent") -> List[KBEntry]:
        with self._lock:
            rows = list(self._entries.values())
        if status:
            rows = [e for e in rows if e.status == status]
        keyfn = {
            "hits": lambda e: (-e.hit_count, e.last_used),
            "recent": lambda e: e.last_used,
            "created": lambda e: e.created_at,
            "id": lambda e: e.id,
        }.get(sort, lambda e: e.last_used)
        rows.sort(key=keyfn, reverse=(sort in ("recent", "created")))
        return rows

    # -- mutations ----------------------------------------------------------
    def upsert(self, sig: str, task_type: str, tools: List[str], params: Dict[str, Any]) -> KBEntry:
        with self._lock:
            existing = self._by_sig.get(sig)
            if existing:
                entry = self._entries