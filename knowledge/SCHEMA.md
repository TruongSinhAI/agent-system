"""Knowledge entry schema, validation, and linting.

Schema (YAML frontmatter of every knowledge markdown file):

    id: str                 # stable slug, unique
    kind: pattern|pitfall|procedure|fact
    claim: str              # one sentence, <= 200 chars
    evidence: list[str]     # task_ids that support the claim (non-empty)
    support_count: int      # >= 1
    created: str            # ISO-8601 date
    last_verified: str      # ISO-8601 date
    ttl_days: int           # default 90 for patterns, 30 for facts
    superseded_by: str|None # id of entry that replaces this one

Required fields: id, kind, claim, evidence, support_count, created,
last_verified, ttl_days. `superseded_by` is optional (None when live).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

try:  # PyYAML is optional; a minimal fallback parser is provided below.
    import yaml  # type: ignore
except Exception:  # pragma: no cover
    yaml = None  # type: ignore


REQUIRED_FIELDS: tuple[str, ...] = (
    "id",
    "kind",
    "claim",
    "evidence",
    "support_count",
    "created",
    "last_verified",
    "ttl_days",
)

OPTIONAL_FIELDS: tuple[str, ...] = ("superseded_by",)

CLAIM_MAX_LEN = 200

DEFAULT_TTL_DAYS: dict[str, int] = {
    "pattern": 90,
    "pitfall": 90,
    "procedure": 90,
    "fact": 30,
}

# Polarity markers used to detect contradictions between same-kind entries.
_NEGATION = re.compile(
    r"\b(?:never|not|no|cannot|can't|won't|doesn't|do not|don't|avoid|fails?|breaks?)\b",
    re.IGNORECASE,
)


class Kind(str, Enum):
    PATTERN = "pattern"
    PITFALL = "pitfall"
    PROCEDURE = "procedure"
    FACT = "fact"


@dataclass(frozen=True)
class Entry:
    id: str
    kind: str
    claim: str
    evidence: tuple[str, ...]
    support_count: int
    created: str
    last_verified: str
    ttl_days: int
    superseded_by: str | None = None
    path: Path | None = None
    embedding: tuple[float, ...] | None = None

    @property
    def is_stale(self) -> bool:
        return self.age_days() > self.ttl_days

    def age_days(self, today: date | None = None) -> int:
        return (today or date.today()) - _parse_date(self.last_verified)


@dataclass
class LintReport:
    orphans: list[Entry] = field(default_factory=list)
    stale: list[Entry] = field(default_factory=list)
    contradictions: list[tuple[Entry, Entry, float]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    def render(self) -> str:
        lines: list[str] = []
        lines.append(f"orphans: {len(self.orphans)}")
        for e in self.orphans:
            lines.append(f"  - {e.id} (never retrieved)")
        lines.append(f"stale: {len(self.stale)}")
        for e in self.stale:
            lines.append(
                f"  - {e.id} ({e.age_days()}d > ttl {e.ttl_days}d, kind={e.kind})"
            )
        lines.append(f"contradictions: {len(self.contradictions)}")
        for a, b, sim in self.contradictions:
            lines.append(f"  - {a.id} <-> {b.id} (similarity {sim:.2f})")
        for err in self.errors:
            lines.append(f"error: {err}")
        return "\n".join(lines)


# --------------------------------------------------------------------------
# parsing / validation
# --------------------------------------------------------------------------


def parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    if not text.startswith("---"):
        raise ValueError("missing YAML frontmatter")
    end = text.find("\n---", 3)
    if end == -1:
        raise ValueError("unterminated YAML frontmatter")
    raw = text[3:end].strip("\n")
    body = text[end + 4 :].lstrip("\n")
    if yaml is not None:
        data = yaml.safe_load(raw) or {}
    else:
        data = _tiny_yaml(raw)
    if not isinstance(data, dict):
        raise ValueError("frontmatter is not a mapping")
    return data, body


def _tiny_yaml(raw: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for line in raw.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, _, val = line.partition(":")
        val = val.strip()
        if val.startswith("[") and val.endswith("]"):
            out[key.strip()] = [v.strip().strip("'\"") for v in val[1:-1].split(",") if v.strip()]
        elif val in ("", "null", "~", "None"):
            out[key.strip()] = None
        elif val.isdigit():
            out[key.strip()] = int(val)
        else:
            out[key.strip()] = val.strip("'\"")
    return out


def _parse_date(value: str) -> date:
    return datetime.fromisoformat(str(value)).date()


def validate(entry: Mapping[str, Any], path: Path | None = None) -> Entry:
    """Return an Entry or raise ValueError listing every problem found."""
    problems: list[str] = []

    for f in REQUIRED_FIELDS:
        if f not in entry or entry[f] is None:
            problems.append(f"missing required field: {f}")

    for f in entry:
        if f not in REQUIRED_FIELDS and f not in OPTIONAL_FIELDS:
            problems.append(f"unknown field: {f}")

    kind = str(entry.get("kind", ""))
    if "kind" in entry and kind not in {k.value for k in Kind}:
        problems.append(f"invalid kind: {kind!r}")

    claim = str(entry.get("claim", ""))
    if "claim" in entry and (not claim or len(claim) > CLAIM_MAX_LEN):
        problems.append(f"claim must be 1..{CLAIM_MAX_LEN} chars (got {len(claim)})")

    evidence = entry.get("evidence") or []
    if not isinstance(evidence, list) or not evidence:
        problems.append("evidence must be a non-empty list of task_ids")
    elif not all(isinstance(t, str) and t.strip() for t in evidence):
        problems.append("evidence must contain non-empty task_id strings")

    sc = entry.get("support_count")
    if "support_count" in entry and (not isinstance(sc, int) or sc < 1):
        problems.append("support_count must be an integer >= 1")

    ttl = entry.get("ttl_days")
    if "ttl_days" in entry and (not isinstance(ttl, int) or ttl < 1):
        problems.append("ttl_days must be an integer >= 1")

    for df in ("created", "last_verified"):
        if df in entry:
            try:
                _parse_date(str(entry[df]))
            except Exception:
                problems.append(f"{df} must be an ISO-8601 date")

    if problems:
        where = f" ({path})" if path else ""
        raise ValueError(f"invalid knowledge entry{where}: " + "; ".join(problems))

    return Entry(
        id=str(entry["id"]),
        kind=kind,
        claim=claim,
        evidence=tuple(evidence),
        support_count=int(sc),
        created=str(entry["created"]),
        last_verified=str(entry["last