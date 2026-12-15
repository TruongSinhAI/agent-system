"""`knowledge` command group.

Subcommands
-----------
``list``      approved entries, with retrieval hit counts.
``stats``     retrieval count, avg tokens saved, success delta per entry.
``promote``   move an entry to ``approved`` (eligible for injection).
``retire``    move an entry to ``retired`` (kept for audit, never injected).
``export``    render the knowledge base as a Markdown handbook.

``stats`` derives its row set from the *union* of the entry store and the
injected-entry IDs recorded in the ledger, so entries that have never been
injected still surface (with zeroed metrics) instead of silently disappearing.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterator, List, Mapping, Optional, Sequence

import click

KB_HOME = Path(os.environ.get("KB_HOME", Path.home() / ".local" / "share" / "kb"))
ENTRIES_FILE = Path(os.environ.get("KB_ENTRIES", KB_HOME / "knowledge.json"))
LEDGER_FILE = Path(os.environ.get("KB_LEDGER", KB_HOME / "ledger.jsonl"))

STATUS_CANDIDATE = "candidate"
STATUS_APPROVED = "approved"
STATUS_RETIRED = "retired"
STATUSES = (STATUS_CANDIDATE, STATUS_APPROVED, STATUS_RETIRED)

INJECT_EVENT = "inject"


def _utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------- #
# entries
# --------------------------------------------------------------------------- #


@dataclass
class KnowledgeEntry:
    entry_id: str
    topic: str
    content: str
    status: str = STATUS_CANDIDATE
    created_at: str = field(default_factory=_utcnow)
    updated_at: str = field(default_factory=_utcnow)

    @classmethod
    def from_dict(cls, raw: Mapping) -> "KnowledgeEntry":
        status = str(raw.get("status", STATUS_CANDIDATE))
        if status not in STATUSES:
            raise click.ClickException(
                f"entry {raw.get('id')!r} has unknown status {status!r}"
