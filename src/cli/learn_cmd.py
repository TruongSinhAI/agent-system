"""`agentctl learn` — knowledge-base inspection, promotion, pruning, and export.

Subcommands
-----------
``learn digest --since 7d``        markdown summary: new KB entries, top 5
                                   most-reused patterns, tasks with no KB match
``learn promote <entry_id> --to rules``
                                   turn a high-hit_count KB entry into an
                                   enforced rule in ``rules/active.yaml``
``learn prune --stale-days 30``    archive entries with ``hit_count == 0`` and
                                   ``last_used`` older than N days
``learn export --format json|md``  dump the KB for review or backup

Register with ``register(subparsers)`` from the main argparse entrypoint, or
call ``main(argv)`` directly.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

KB_DIR = Path(os.environ.get("AGENTCTL_HOME", Path.home() / ".agentctl"))
KB_FILE = KB_DIR / "kb.json"
ARCHIVE_DIR = KB_DIR / "archive"
RULES_FILE = KB_DIR / "rules" / "active.yaml"

TOP_PATTERNS = 5
DEFAULT_STALE_DAYS = 30
PROMOTE_MIN_HITS = 5


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_ts(value: Any) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def parse_duration(text: str) -> timedelta:
    """Parse ``7d``, ``24h``, ``30m``, ``2w``, or a bare number of days."""
    text = (text or "").strip().lower()
    if not text:
        raise ValueError("empty duration")
    units = {"w": 7, "d": 1, "h": 1 / 24, "m": 1 / 1440, "s": 1 / 86400}
    if text[-1] in units:
        try:
            amount = float(text[:-1])
        except ValueError:
            raise ValueError(f"bad duration: {text!r}") from None
        return timedelta(days=amount * units[text[-1]])
    try:
        return timedelta(days=float(text))
    except ValueError:
        raise ValueError(f"bad duration: {text!r}") from None


def _yaml_scalar(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value)
    if any(ch in text for ch in ":#{}[]&*!|>%@`\"'\n") or text != text.strip():
        return json.dumps(text)
    return text


def _dump_yaml(data: Any, indent: int = 0) -> List[str]:
    pad = "  " * indent
    lines: List[str] = []
    if isinstance(data, dict):
        for key, value in data.items():
            if isinstance(value, (dict, list)) and value:
                lines.append(f"{pad}{key}:")
                lines.extend(_dump_yaml(value, indent + 1))
            else:
                lines.append(f"{pad}{key}: {_yaml_scalar(value)}")
    elif isinstance(data, list):
        for item in data:
            if isinstance(item, dict) and item:
                block = _dump_yaml(item, indent + 1)
                head, *rest = block
                lines.append(f"{pad}- {head.strip()}")
                lines.extend(rest)
            else:
                lines.append(f"{pad}- {_yaml_scalar(item)}")
    else:
        lines.append(f"{pad}{_yaml_scalar(data)}")
    return lines


def write_yaml(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(_dump_yaml(data)) + "\n", encoding="utf-8")


# --------------------------------------------------------------------------- #
# KB store
# --------------------------------------------------------------------------- #
@dataclass
class KBEntry:
    entry_id: str
    pattern: str
    hit_count: int = 0
    created_at: datetime = field(default_factory=_now)
    last_used: Optional[datetime] = None
    source: str = "agent"
    tags: List[str] = field(default_factory=list)
    notes: str = ""

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "KBEntry":
        return cls(
            entry_id=str(raw.get("id") or raw.get("entry_id") or ""),
            pattern=str(raw.get("pattern") or raw.get("text") or ""),
            hit_count=int(raw.get("hit_count") or 0),
            created_at=_parse_ts(raw.get("created_at")) or _now(),
            last_used=_parse_ts(raw.get("last_used")),
            source=str(raw.get("source") or "agent"),
            tags=list(raw.get("tags") or []),
            notes=str(raw.get("notes") or ""),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.entry_id,
            "pattern": self.pattern,
            "hit_count": self.hit_count,
            "created_at": self.created_at.isoformat(),
            "last_used": self.last_used.isoformat() if self.last_used else None,
            "source": self.source,
            "tags": self.tags,
            "notes": self.notes,
        }


@dataclass
class KB:
    entries: List[KBEntry] = field(default_factory=list)
    unmatched_tasks: List[Dict[str, Any]] = field(default_factory=list)

    @classmethod
    def load(cls, path: Path = KB_FILE) -> "KB":
        if not path.exists():
            return cls()
        raw = json.loads(path.read_text(encoding="utf-8") or "{}")
        if isinstance(raw, list):
            raw = {"entries": raw}
        return cls(
            entries=[KBEntry.from_dict(e) for e in raw.get("entries", [])],
            unmatched_tasks=list(raw.get("unmatched_tasks", [])),
        )

    def save(self, path: Path = KB_FILE) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "entries": [e.to_dict() for e in self.entries],
            "unmatched_tasks": self.unmatched_tasks,
        }
        path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    def get(self, entry_id: str) -> Optional[KBEntry]:
        for entry in self.entries:
            if entry.entry_id == entry_id:
                return entry
        return None


# --------------------------------------------------------------------------- #
# learn digest
# --------------------------------------------------------------------------- #
def cmd_digest(args: argparse.Namespace) -> int:
    kb = KB.load()
    cutoff = _now