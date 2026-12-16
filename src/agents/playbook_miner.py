```python
#!/usr/bin/env python3
"""Weekly playbook miner.

Queries `knowledge/base.jsonl` for task signatures that occurred at least
`min_occurrences` times with a 100% success rate, distils each into a reusable
playbook, and writes it to `knowledge/playbooks/<slug>.md`.

Each playbook contains:
  * the canonical step sequence
  * the exact tool call order
  * median duration
  * median token cost
  * a "Known edge cases" section

The top `max_inject` playbooks by frequency are auto-injected into the system
prompt for lightweight signature matching against incoming tasks.  Every
playbook application is logged to `knowledge/playbook_hits.jsonl` so that
hit-rate can be measured.

Configuration lives in `config/playbooks.yaml`:

    min_occurrences: 5
    max_inject: 3
"""

from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[1] if "__file__" in globals() else Path.cwd()
BASE_JSONL = ROOT / "knowledge" / "base.jsonl"
PLAYBOOK_DIR = ROOT / "knowledge" / "playbooks"
HITS_LOG = ROOT / "knowledge" / "playbook_hits.jsonl"
CONFIG_PATH = ROOT / "config" / "playbooks.yaml"

DEFAULT_CONFIG: Dict[str, Any] = {
    "min_occurrences": 5,
    "max_inject": 3,
}

# A signature must share at least this fraction of its significant tokens with
# an incoming task before the playbook is considered a match.
MATCH_THRESHOLD = 0.6
STOPWORDS = frozenset(
    """a an the and or of to for with without in on at by from as is are was
    were be been being do does did done it its this that these those i we you
    they he she my our your their please use using using""".split()
)


# --------------------------------------------------------------------------- #
# config
# --------------------------------------------------------------------------- #
def load_config(path: Path = CONFIG_PATH) -> Dict[str, Any]:
    """Read `config/playbooks.yaml`, falling back to built-in defaults."""
    cfg = dict(DEFAULT_CONFIG)
    if not path.exists():
        return cfg
    try:
        import yaml  # type: ignore

        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:
        data = _parse_simple_yaml(path.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        for key in ("min_occurrences", "max_inject"):
            if key in data and data[key] is not None:
                try:
                    cfg[key] = int(data[key])
                except (TypeError, ValueError):
                    pass
    return cfg


def _parse_simple_yaml(text: str) -> Dict[str, Any]:
    """Minimal `key: value` parser used when PyYAML is unavailable."""
    out: Dict[str, Any] = {}
    for line in text.splitlines():
        line = line.split("#", 1)[0].rstrip()
        if not line or ":" not in line or line.startswith((" ", "-")):
            continue
        key, _, value = line.partition(":")
        value = value.strip().strip("'\"")
        out[key.strip()] = value
    return out


def ensure_config(path: Path = CONFIG_PATH) -> None:
    if path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "# Playbook miner configuration\n"
        f"min_occurrences: {DEFAULT_CONFIG['min_occurrences']}\n"
        f"max_inject: {DEFAULT_CONFIG['max_inject']}\n",
        encoding="utf-8",
    )


# --------------------------------------------------------------------------- #
# records
# --------------------------------------------------------------------------- #
@dataclass
class Run:
    """One recorded task execution from base.jsonl."""

    signature: str
    steps: List[str]
    tool_calls: List[str]
    duration_ms: float
    token_cost: float
    success: bool
    ts: str = ""
    edge_cases: List[str] = field(default_factory=list)


@dataclass
class Playbook:
    slug: str
    signature: str
    count: int
    steps: List[str]
    tool_calls: List[str]
    median_duration_ms: float
    median_token_cost: float
    edge_cases: List[str]
    examples: List[str] = field(default_factory=list)

    def to_markdown(self) -> str:
        lines = [
            f"# Playbook: {self.signature}",
            "",
            f"- slug: `{self.slug}`",
            f"- occurrences: {self.count}",
            "- success rate: 100%",
            f"- median duration: {_fmt_duration(self.median_duration_ms)}",
            f"- median token cost: {int(self.median_token_cost)} tokens",
            "",
            "## Canonical step sequence",
            "",
        ]
        lines += [f"{i}. {s}" for i, s in enumerate(self.steps, 1)]
        lines += ["", "## Exact tool call order", ""]
        lines += [f"{i}. `{t}`" for i, t in enumerate(self.tool_calls, 1)]
        lines += ["", "## Known edge cases", ""]
        if self.edge_cases:
            lines += [f"- {e}" for e in self.edge_cases]
        else:
            lines.append("- None recorded.")
        if self.examples:
            lines += ["", "## Example task signatures", ""]
            lines += [f"- `{e}`" for e in self.examples[:5]]
        lines.append("")
        return "\n".join(lines)


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _fmt_duration(ms: float) -> str:
    if ms >= 60_000:
        return f"{ms / 60_000:.1f} min"
    if ms >= 1_000:
        return f"{ms / 1_000:.1f} s"
    return f"{ms:.0f} ms"


def slugify(text: str, maxlen: int = 60) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:maxlen].strip("-") or "playbook"


def normalize_signature(text: str) -> str:
    text = re.sub(r"\d+", "#", str(text).lower())
    text = re.sub(r"[^\w\s]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def tokens(text: str) -> frozenset:
    return frozenset(
        t for