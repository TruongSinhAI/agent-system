```python
"""system mine — recurring-pattern discovery for the knowledge base.

Groups knowledge base entries by ``task_type`` and by similarity of their
``input_signature``, surfaces the top 10 recurring patterns (frequency,
average duration, tool chain) and materialises each one as a reusable
playbook at ``knowledge/playbooks/<pattern_slug>.md``.

Registered as the ``system mine`` subcommand in ``cli/main.py`` and
scheduled as a nightly cron job that appends newly discovered patterns to
``knowledge/playbooks/INDEX.md``.
"""

from __future__ import annotations

import argparse
import hashlib
import re
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Iterable, Iterator, Sequence

KB_ROOT = Path("knowledge")
PLAYBOOK_DIR = KB_ROOT / "playbooks"
INDEX_PATH = PLAYBOOK_DIR / "INDEX.md"
CRON_MARK = "# system-mine nightly"
TOP_N = 10
SIMILARITY_THRESHOLD = 0.82
WINDOW_RE = re.compile(r"^(\d+)([mhdw])$", re.IGNORECASE)
UNIT_DAYS = {"m": 1 / 30, "h": 1 / 24, "d": 1, "w": 7}


# --------------------------------------------------------------------------- #
# window parsing
# --------------------------------------------------------------------------- #
def parse_window(spec: str) -> timedelta:
    """Parse a human window spec such as ``7d``, ``36h``, ``30m`` or ``2w``."""
    match = WINDOW_RE.match(spec.strip())
    if not match:
        raise argparse.ArgumentTypeError(
            f"invalid window {spec!r}; expected <count><m|h|d|w>, e.g. 7d"
        )
    count, unit = int(match.group(1)), match.group(2).lower()
    return timedelta(days=count * UNIT_DAYS[unit])


# --------------------------------------------------------------------------- #
# records
# --------------------------------------------------------------------------- #
@dataclass
class Entry:
    task_type: str
    input_signature: str
    duration_s: float
    tool_chain: Sequence[str]
    prompt_skeleton: str = ""
    ts: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


@dataclass
class Pattern:
    task_type: str
    signature: str
    slug: str
    frequency: int
    avg_duration_s: float
    tool_chain: Sequence[str]
    prompt_skeleton: str
    members: list[Entry] = field(default_factory=list)

    @property
    def key(self) -> str:
        return f"{self.task_type}::{self.signature}"


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:64] or hashlib.sha1(text.encode()).hexdigest()[:10]


def _similar(a: str, b: str) -> float:
    if a == b:
        return 1.0
    return SequenceMatcher(None, a, b).ratio()


# --------------------------------------------------------------------------- #
# grouping
# --------------------------------------------------------------------------- #
def group_entries(entries: Iterable[Entry]) -> list[Pattern]:
    """Group by task_type, then cluster signatures above the similarity floor."""
    by_task: dict[str, list[Entry]] = defaultdict(list)
    for entry in entries:
        by_task[entry.task_type].append(entry)

    patterns: list[Pattern] = []
    for task_type, members in by_task.items():
        clusters: list[list[Entry]] = []
        for entry in sorted(members, key=lambda e: e.ts):
            for cluster in clusters:
                if _similar(cluster[0].input_signature, entry.input_signature) >= SIMILARITY_THRESHOLD:
                    cluster.append(entry)
                    break
            else:
                clusters.append([entry])
        for cluster in clusters:
            sig = cluster[0].input_signature
            chain: list[str] = []
            for entry in cluster:
                for tool in entry.tool_chain:
                    if tool not in chain:
                        chain.append(tool)
            patterns.append(
                Pattern(
                    task_type=task_type,
                    signature=sig,
                    slug=_slugify(f"{task_type}-{sig}"),
                    frequency=len(cluster),
                    avg_duration_s=sum(e.duration_s for e in cluster) / len(cluster),
                    tool_chain=chain,
                    prompt_skeleton=cluster[0].prompt_skeleton,
                    members=cluster,
                )
            )
    patterns.sort(key=lambda p: (p.frequency, p.avg_duration_s), reverse=True)
    return patterns[:TOP_N]


# --------------------------------------------------------------------------- #
# rendering
# --------------------------------------------------------------------------- #
PROMPT_SKELETON = """## Prompt skeleton

```
[task_type] {task_type}
[signature] {signature}
[instructions]
{body}
[constraints]
- tool chain: {chain}
- target duration: {duration}
```
"""


def render_playbook(pattern: Pattern, discovered: datetime) -> str:
    return (
        f"# Playbook: {pattern.task_type}\n\n"
        f"- slug: `{pattern.slug}`\n"
        f"- signature: `{pattern.signature}`\n"
        f"- frequency: {pattern.frequency}\n"
        f"- avg duration: {pattern.avg_duration_s:.1f}s\n"
        f"- tool chain: {' -> '.join(pattern.tool_chain) or '(none)'}\n"
        f"- discovered: {discovered.isoformat()}\n\n"
        + PROMPT_SKELETON.format(
            task_type=pattern.task_type,
            signature=pattern.signature,
            body=pattern.prompt_skeleton or "(no skeleton recorded)",
            chain=" -> ".join(pattern.tool_chain) or "(none)",
            duration=f"{pattern.avg_duration_s:.1f}s",
        )
    )


def render_index_row(pattern: Pattern, discovered: datetime) -> str:
    return (
        f"| {discovered.date().isoformat()} | `{pattern.slug}` | {pattern.task_type} "
        f"| {pattern.frequency} | {pattern.avg_duration_s:.1f}s "
        f"| {' -> '.join(pattern.tool_chain) or '(none)'} |\n"
    )


INDEX_HEADER = (
    "# Playbook index\n\n"
    "Appended nightly by `system mine`.\n\n"
    "| discovered | slug | task_type | frequency | avg duration | tool chain |\n"
    "| --- | --- | --- | --- | --- | --- |\n"
)


# --------------------------------------------------------------------------- #
# command
# --------------------------------------------------------------------------- #
def run_mine(window: timedelta, dry_run: bool = False) -> list[Pattern]:
    entries = load_entries(window)
    patterns = group_entries(entries)
    if dry_run or not patterns:
        return patterns

    PLAYBOOK_DIR.mkdir(parents=True, exist_ok=True)
    discovered = datetime.now(timezone.utc)
    known = {p.stem for p in PLAYBOOK_DIR.glob("*.md") if p.name != "INDEX.md"}
    fresh: list[Pattern] = []
    for pattern in patterns:
        (PLAYBOOK_DIR / f"{pattern.slug}.md").write_text(
            render_playbook(pattern, discovered), encoding="utf-8"
        )
        if pattern.slug not in known:
            fresh.append(pattern)

    if not INDEX_PATH.exists():
        INDEX_PATH.write_text