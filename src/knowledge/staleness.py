```python
#!/usr/bin/env python3
"""kb — knowledge-base hygiene tooling.

`kb audit` flags stale knowledge-base entries and moves them to
data/knowledge/archive/ with `status: stale`, then prints a weekly digest
of stale vs. active entries.

An entry is flagged when:
  1. (now - created_at) > 30 days AND hit_count == 0   (unused), or
  2. the entry's strategy_notes reference a tool/version that is no longer
     present in the current tool registry.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

KB_DIR = Path("data/knowledge")
ARCHIVE_DIR = KB_DIR / "archive"
REGISTRY_FILE = Path("data/tools/registry.json")
STALE_AFTER = timedelta(days=30)

# tool/version references look like: "tool=rg@2.1.0", "rg 2.1.0", "tool:rg v2.1"
TOOL_REF_RE = re.compile(
    r"(?:tool[=:]?\s*|@)?(?P<name>[A-Za-z_][A-Za-z0-9_.-]*)"
    r"(?:\s*@\s*|\s+v)?(?P<version>\d+(?:\.\d+)*)",
)


@dataclass
class Entry:
    path: Path
    data: dict
    reasons: list[str] = field(default_factory=list)

    @property
    def entry_id(self) -> str:
        return self.data.get("id", self.path.stem)

    @property
    def title(self) -> str:
        return self.data.get("title", self.entry_id)


def parse_created_at(raw: str) -> datetime:
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def load_registry(path: Path = REGISTRY_FILE) -> set[tuple[str, str]]:
    """Return the set of (tool_name, version) pairs in the current registry."""
    if not path.exists():
        return set()
    payload = json.loads(path.read_text())
    tools = payload.get("tools", payload) if isinstance(payload, dict) else payload
    known: set[tuple[str, str]] = set()
    for item in tools:
        if isinstance(item, str):
            name, _, version = item.partition("@")
            known.add((name, version or "*"))
        elif isinstance(item, dict):
            known.add((item["name"], str(item.get("version", "*"))))
    return known


def referenced_tools(notes: str) -> Iterable[tuple[str, str]]:
    for m in TOOL_REF_RE.finditer(notes or ""):
        yield m.group("name"), m.group("version")


def audit_entry(entry: Entry, now: datetime, registry: set[tuple[str, str]]) -> Entry:
    created = parse_created_at(entry.data["created_at"])
    if now - created > STALE_AFTER and int(entry.data.get("hit_count", 0)) == 0:
        entry.reasons.append("unused for >30 days")

    for name, version in referenced_tools(entry.data.get("strategy_notes", "")):
        if (name, version) not in registry and (name, "*") not in registry:
            entry.reasons.append(f"references missing tool {name}@{version}")
    return entry


def archive(entry: Entry) -> Path:
    ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
    entry.data["status"] = "stale"
    entry.data["stale_at"] = datetime.now(timezone.utc).isoformat()
    entry.data["stale_reasons"] = entry.reasons
    dest = ARCHIVE_DIR / entry.path.name
    dest.write_text(json.dumps(entry.data, indent=2, sort_keys=True) + "\n")
    if dest != entry.path:
        entry.path.unlink()
    return dest


def digest(stale: list[Entry], active: int, moved: list[Path]) -> str:
    lines = [
        f"KB weekly digest — {datetime.now(timezone.utc):%Y-%m-%d}",
        f"  stale:  {len(stale)}",
        f"  active: {active}",
    ]
    for e in stale:
        lines.append(f"  - {e.entry_id}: {'; '.join(e.reasons)}")
    if moved:
        lines.append(f"  archived {len(moved)} entr(ies) to {ARCHIVE_DIR}/")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="kb")
    sub = parser.add_subparsers(dest="cmd", required=True)
    audit = sub.add_parser("audit", help="flag and archive stale entries")
    audit.add_argument("--dry-run", action="store_true", help="report without moving")
    args = parser.parse_args(argv)

    now = datetime.now(timezone.utc)
    registry = load_registry()
    entries = [
        Entry(path=p, data=json.loads(p.read_text()))
        for p in sorted(KB_DIR.glob("*.json"))
    ]

    stale, active = [], []
    for entry in entries:
        if entry.data.get("status") == "stale":
            active.append(entry)
            continue
        (stale if audit_entry(entry, now, registry).reasons else active).append(entry)

    moved = [] if args.dry_run else [archive(e) for e in stale]
    print(digest(stale, len(active), moved))
    return 0


if __name__ == "__main__":
    sys.exit(main())
```