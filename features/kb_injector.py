```python
"""Prompt-context injector for prior successful runs.

Runs before task execution, queries the KnowledgeBase for similar task
signatures, and prepends a ``PRIOR SUCCESSFUL RUNS`` block to the prompt
when at least one hit clears the similarity threshold.

Gating
------
``KB_INJECT=1``      enable the injector (default: off, prompt untouched)
``KB_INJECT_K=3``    number of hits to request from the KnowledgeBase
``KB_INJECT_MIN_SIM=0.75``  similarity floor for a hit to be included
``KB_SHADOW=1``      force shadow mode on (log block, do not send it)
``KB_SHADOW_START``  ISO-8601 timestamp that begins the 48h shadow window;
                     when unset, the window is opened on first activation
                     and persisted to ``KB_SHADOW_STATE``.
``KB_SHADOW_HOURS=48``  length of the shadow window
``KB_TELEMETRY_SINK``  dotted path to a callable(event: dict) -> None

Telemetry
---------
One ``kb_hit`` or ``kb_miss`` event per task, carrying hit count, best
similarity, block size, and estimated token overhead.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterable, Sequence

DEFAULT_K = 3
DEFAULT_MIN_SIMILARITY = 0.75
DEFAULT_SHADOW_HOURS = 48.0
BLOCK_HEADER = "PRIOR SUCCESSFUL RUNS"
CHARS_PER_TOKEN = 4


# --------------------------------------------------------------------------
# Telemetry
# --------------------------------------------------------------------------

def _stderr_sink(event: dict) -> None:
    import sys

    sys.stderr.write(json.dumps(event, sort_keys=True) + "\n")


def _resolve_sink(spec: str | None) -> Callable[[dict], None]:
    if not spec:
        return _stderr_sink
    module_name, _, attr = spec.rpartition(".")
    module = __import__(module_name or spec) if not module_name else __import__(
        module_name, fromlist=[attr]
    )
    return getattr(module, attr)


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


def _parse_ts(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# --------------------------------------------------------------------------
# Result containers
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Hit:
    task_signature: str
    similarity: float
    tool_sequence: Sequence[str]
    duration_s: float
    token_cost: int


@dataclass
class InjectionResult:
    enabled: bool
    shadow: bool
    injected: bool
    block: str = ""
    hits: tuple[Hit, ...] = ()
    estimated_tokens: int = 0
    reason: str = ""


# --------------------------------------------------------------------------
# Injector
# --------------------------------------------------------------------------

class PromptContextInjector:
    """Prepends prior successful runs to a prompt, behind a feature flag."""

    def __init__(
        self,
        knowledge_base,
        *,
        telemetry_sink: Callable[[dict], None] | None = None,
        state_path: str | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.kb = knowledge_base
        self.telemetry = telemetry_sink or _resolve_sink(
            os.environ.get("KB_TELEMETRY_SINK")
        )
        self.state_path = state_path or os.environ.get("KB_SHADOW_STATE")
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._k = _env_int("KB_INJECT_K", DEFAULT_K)
        self._min_sim = _env_float("KB_INJECT_MIN_SIM", DEFAULT_MIN_SIMILARITY)
        self._shadow_hours = _env_float("KB_SHADOW_HOURS", DEFAULT_SHADOW_HOURS)

    # -- gating ------------------------------------------------------------

    def enabled(self) -> bool:
        return _env_flag("KB_INJECT")

    def _shadow_start(self) -> datetime | None:
        explicit = _parse_ts(os.environ.get("KB_SHADOW_START"))
        if explicit is not None:
            return explicit
        return self._load_persisted_start()

    def _load_persisted_start(self) -> datetime | None:
        if not self.state_path:
            return None
        try:
            with open(self.state_path, "r", encoding="utf-8") as fh:
                return _parse_ts(json.load(fh).get("shadow_start"))
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def _persist_shadow_start(self, start: datetime) -> None:
        if not self.state_path:
            return
        try:
            with open(self.state_path, "w", encoding="utf-8") as fh:
                json.dump({"shadow_start": start.isoformat()}, fh)
        except OSError:
            pass

    def in_shadow_mode(self) -> bool:
        if _env_flag("KB_SHADOW"):
            return True
        start = self._shadow_start()
        if start is None:
            start = self._now()
            self._persist_shadow_start(start)
        return self._now() < start + timedelta(hours=self._shadow_hours)

    # -- formatting --------------------------------------------------------

    @staticmethod
    def _format_block(hits: Iterable[Hit]) -> str:
        lines = [BLOCK_HEADER]
        for i, hit in enumerate(hits, start=1):
            lines.append(
                f"{i}. tools={'>'.join(hit.tool_sequence)} "
                f"duration={hit.duration_s:.1f}s "
                f"tokens={hit.token_cost} "
                f"similarity={hit.similarity:.2f}"
            )
        lines.append(f"END {BLOCK_HEADER}")
        return "\n".join(lines)

    @staticmethod
    def _estimate_tokens(text: str) -> int:
        return max(1, (len(text) + CHARS_PER_TOKEN - 1) // CHARS_PER_TOKEN)

    @staticmethod
    def _coerce_hit(raw) -> Hit | None:
        try:
            sim = float(raw["similarity"])
        except (KeyError, IndexError, TypeError, ValueError):
            return None
        return Hit(
            task_signature=str(raw.get("task_signature", "")),
            similarity=sim,
            tool_sequence=tuple(raw.get("tool_sequence") or ()),
            duration_s=float(raw.get("duration_s") or 0.0),
            token_cost=int(raw.get("token_cost") or 0),
        )

    # -- entry point -------------------------------------------------------

    def prepare(self, task