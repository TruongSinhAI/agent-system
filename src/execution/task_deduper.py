```python
"""Task execution cache.

Provides a pre-execution cache lookup keyed on the normalized prompt
signature plus a parameter hash. On a hit whose stored execution was
successful, the cached result is returned and the KB entry's
``reuse_count`` is incremented, skipping re-execution entirely.

The cache is opt-out per task via the ``--no-cache`` flag, and entries
expire after 24 hours for time-sensitive task types.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, Mapping, Optional

CACHE_VERSION = "1"
TIME_SENSITIVE_TTL_SECONDS = 24 * 60 * 60  # 24h
DEFAULT_TTL_SECONDS = None  # time-insensitive tasks never expire

TIME_SENSITIVE_TASK_TYPES = frozenset(
    {
        "price-check",
        "weather",
        "news-scan",
        "health-probe",
        "live-metrics",
        "availability",
    }
)

_WHITESPACE_RE = re.compile(r"\s+")
_PUNCT_RE = re.compile(r"[^\w\s]+")


def normalize_prompt(prompt: str) -> str:
    """Collapse whitespace, drop punctuation, and lowercase a prompt."""
    text = _WHITESPACE_RE.sub(" ", (prompt or "").strip().lower())
    return _PUNCT_RE.sub("", text)


def parameter_hash(parameters: Optional[Mapping[str, Any]]) -> str:
    """Stable hash over the task's parameter set."""
    payload = json.dumps(dict(parameters or {}), sort_keys=True, default=repr)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def cache_key(task_type: str, prompt: str, parameters: Mapping[str, Any]) -> str:
    """Cache key: cache version + normalized prompt signature + parameter hash."""
    signature = normalize_prompt(prompt)
    digest = hashlib.sha256(signature.encode("utf-8")).hexdigest()[:32]
    return f"{CACHE_VERSION}:{task_type}:{digest}:{parameter_hash(parameters)}"


@dataclass
class CacheEntry:
    key: str
    result: Any
    success: bool
    created_at: float = field(default_factory=time.time)
    expires_at: Optional[float] = None
    reuse_count: int = 0

    def expired(self, now: Optional[float] = None) -> bool:
        if self.expires_at is None:
            return False
        return (now if now is not None else time.time()) >= self.expires_at


def ttl_for(task_type: str) -> Optional[float]:
    """Time-sensitive task types expire after 24h; others are retained."""
    if task_type in TIME_SENSITIVE_TASK_TYPES:
        return TIME_SENSITIVE_TTL_SECONDS
    return DEFAULT_TTL_SECONDS


class TaskCache:
    """In-process cache of prior task executions."""

    def __init__(self, store: Optional[Dict[str, CacheEntry]] = None) -> None:
        self._store: Dict[str, CacheEntry] = dict(store or {})

    def get(self, key: str) -> Optional[CacheEntry]:
        entry = self._store.get(key)
        if entry is None:
            return None
        if entry.expired():
            del self._store[key]
            return None
        return entry

    def put(self, key: str, result: Any, success: bool, task_type: str) -> CacheEntry:
        ttl = ttl_for(task_type)
        entry = CacheEntry(
            key=key,
            result=result,
            success=success,
            expires_at=None if ttl is None else time.time() + ttl,
        )
        self._store[key] = entry
        return entry

    def increment_reuse(self, entry: CacheEntry) -> int:
        entry.reuse_count += 1
        return entry.reuse_count

    def keys(self) -> Iterable[str]:
        return tuple(self._store)

    def __len__(self) -> int:
        return len(self._store)


def parse_no_cache(argv: Iterable[str]) -> bool:
    """``--no-cache`` disables the cache for this task invocation."""
    return "--no-cache" in set(argv)


def execute_task(
    task_type: str,
    prompt: str,
    parameters: Mapping[str, Any],
    runner: Callable[[str, Mapping[str, Any]], Any],
    cache: Optional[TaskCache] = None,
    no_cache: bool = False,
    kb_entry: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Run a task, consulting the cache first unless opted out.

    Returns a dict with ``result``, ``cache_hit`` and ``reuse_count``.
    """
    cache = cache if cache is not None else TaskCache()
    key = cache_key(task_type, prompt, parameters)

    if not no_cache:
        entry = cache.get(key)
        if entry is not None and entry.success:
            reuse_count = cache.increment_reuse(entry)
            if kb_entry is not None and "reuse_count" in kb_entry:
                kb_entry["reuse_count"] = reuse_count
            return {
                "result": entry.result,
                "cache_hit": True,
                "reuse_count": reuse_count,
            }

    result = runner(prompt, parameters)
    cache.put(key, result, success=True, task_type=task_type)
    return {"result": result, "cache_hit": False, "reuse_count": 0}
```