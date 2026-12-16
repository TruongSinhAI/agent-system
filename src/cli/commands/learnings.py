```python
"""CLI entry point.

Registers the top-level command group and all subcommands.

Commands
--------
learnings top     --limit N     most-repeated task signatures (avg duration/tokens)
learnings digest  --since 7d    markdown summary of new KB entries, by task type
learnings search  <query>       semantic + keyword search over the KB
learnings promote <id> --to playbook   write a KB entry into the active prompt playbook
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Sequence

KB_PATH = Path.home() / ".local" / "share" / "agent" / "kb.sqlite3"
PLAYBOOK_PATH = Path.home() / ".config" / "agent" / "playbook.md"
DEFAULT_LIMIT = 20
DEFAULT_SINCE = "7d"


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def _parse_since(value: str) -> datetime:
    """Parse a relative duration such as '7d', '12h', '30m' or an ISO date."""
    value = value.strip()
    match = re.fullmatch(r"(\d+)\s*([smhdw])", value)
    if match:
        amount, unit = int(match.group(1)), match.group(2)
        delta = {
            "s": timedelta(seconds=amount),
            "m": timedelta(minutes=amount),
            "h": timedelta(hours=amount),
            "d": timedelta(days=amount),
            "w": timedelta(weeks=amount),
        }[unit]
        return datetime.now(timezone.utc) - delta
    try:
        return datetime.fromisoformat(value)
    except ValueError as exc:  # pragma: no cover - user error
        raise SystemExit(f"invalid --since value: {value!r}") from exc


def _connect(path: Path = KB_PATH) -> sqlite3.Connection:
    if not path.exists():
        raise SystemExit(f"knowledge base not found at {path}")
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def _signature(row: sqlite3.Row) -> str:
    return row["signature"]


# --------------------------------------------------------------------------
# learnings top
# --------------------------------------------------------------------------
def cmd_learnings_top(args: argparse.Namespace) -> int:
    conn = _connect(args.kb)
    rows = conn.execute(
        """
        SELECT signature,
               COUNT(*)            AS occurrences,
               AVG(duration_ms)    AS avg_duration_ms,
               AVG(tokens)         AS avg_tokens
        FROM kb_entries
        GROUP BY signature
        ORDER BY occurrences DESC, avg_duration_ms DESC
        LIMIT ?
        """,
        (args.limit,),
    ).fetchall()

    if not rows:
        print("no KB entries yet")
        return 1

    print(f"{'#':>3}  {'occ':>4}  {'avg ms':>9}  {'avg tok':>8}  signature")
    for i, row in enumerate(rows, 1):
        print(
            f"{i:>3}  {row['occurrences']:>4}  "
            f"{row['avg_duration_ms'] or 0:>9.0f}  "
            f"{row['avg_tokens'] or 0:>8.1f}  {row['signature']}"
        )
    return 0


# --------------------------------------------------------------------------
# learnings digest
# --------------------------------------------------------------------------
def cmd_learnings_digest(args: argparse.Namespace) -> int:
    since = _parse_since(args.since)
    conn = _connect(args.kb)
    rows = conn.execute(
        """
        SELECT task_type, signature, title, body, created_at
        FROM kb_entries
        WHERE created_at >= ?
        ORDER BY task_type, created_at
        """,
        (since.isoformat(),),
    ).fetchall()

    grouped: dict[str, list[sqlite3.Row]] = {}
    for row in rows:
        grouped.setdefault(row["task_type"] or "unclassified", []).append(row)

    lines = [
        f"# KB digest — since {since.date().isoformat()}",
        "",
        f"{len(rows)} new entr{'y' if len(rows) == 1 else 'ies'} "
        f"in {len(grouped)} task type{'s' if len(grouped) != 1 else ''}.",
        "",
    ]
    if not rows:
        lines.append("_Nothing new._")
    for task_type in sorted(grouped):
        entries = grouped[task_type]
        lines.append(f"## {task_type} ({len(entries)})")
        lines.append("")
        for entry in entries:
            title = entry["title"] or entry["signature"]
            lines.append(f"- **{title}** — `{entry['signature']}`")
            if entry["body"]:
                lines.append(f"  {entry['body'].strip().splitlines()[0]}")
        lines.append("")

    out = "\n".join(lines).rstrip() + "\n"
    if args.output:
        Path(args.output).write_text(out, encoding="utf-8")
        print(f"wrote {args.output}")
    else:
        sys.stdout.write(out)
    return 0


# --------------------------------------------------------------------------
# learnings search
# --------------------------------------------------------------------------
def _score(query_terms: Sequence[str], row: sqlite3.Row) -> float:
    text = f"{row['title'] or ''} {row['body'] or ''} {row['signature']}".lower()
    keyword = sum(2.0 for term in query_terms if term in text)
    semantic = float(row["embedding_score"] or 0.0) if "embedding_score" in row.keys() else 0.0
    return keyword + semantic


def cmd_learnings_search(args: argparse.Namespace) -> int:
    terms = [t.lower() for t in args.query.split() if t]
    if not terms:
        raise SystemExit("search query is empty")
    conn = _connect(args.kb)
    rows = conn.execute(
        "SELECT id, task_type, signature, title, body, created_at FROM kb_entries"
    ).fetchall()

    scored = sorted(
        ((_score(terms, row), row) for row in rows),
        key=lambda pair: pair[0],
        reverse=True,
    )
    hits = [(score, row) for score, row in scored if score > 0][: args.limit]

    if not hits:
        print("no matches")
        return 1

    for score, row in hits:
        print(f"{row['id']}  [{score:.2f}]  {row['task_type'] or '-'}  {row['title'] or row['signature']}")
        if row["body"]:
            print(f"    {row['body'].strip().splitlines()[0]}")
    return 0


# --------------------------------------------------------------------------
# learnings promote
# --------------------------------------------------------------------------
def cmd_learnings_promote(args: argparse.Namespace) -> int:
    if args.to != "playbook":
        raise SystemExit(f"unsupported target {args.to!r} (only 'playbook')")

    conn = _connect(args.kb)
    row = conn.execute(
        "SELECT id, task_type, signature, title, body FROM kb_entries WHERE id = ?",
        (args.id,),
    ).fetchone()
    if row is None:
        raise SystemExit(f"no KB entry with id {args.id}")

    PLAYBOOK_PATH.parent.mkdir(parents=True, exist_ok=True)
    block = (
        f"\n\n## {row['title']