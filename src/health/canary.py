"""Deterministic canary suite for the health subsystem.

Run every 15 minutes with:

    python -m src.health.canary --suite all

Each run appends one result row per task to ``canaries/results.jsonl``.
Any mismatch, exception, or timeout raises ``CANARY_FAIL`` and is appended
to the knowledge base as a failure entry so it shows up in RECENT FAILURES.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence

REPO_ROOT = Path(__file__).resolve().parents[2]
CANARY_DIR = REPO_ROOT / "canaries"
RESULT_LOG = CANARY_DIR / "results.jsonl"
KNOWLEDGE_BASE = REPO_ROOT / "kb" / "entries.jsonl"

SCHEDULE_INTERVAL_SECONDS = 15 * 60
CANARY_ALERT = "CANARY_FAIL"
DEFAULT_TIMEOUT_S = 5.0
FROZEN_EPOCH = 1700000000


# --------------------------------------------------------------------------
# deterministic helpers
# --------------------------------------------------------------------------
def _ord_sum(text: str) -> int:
    return sum(ord(ch) for ch in text)


def _stub_transport(url: str) -> str:
    """Deterministic stand-in for a network fetch (no sockets touched)."""
    return f"STUB<{url}>"


def _backoffs(base: float, factor: float, attempts: int) -> List[float]:
    return [round(base * (factor ** i), 4) for i in range(attempts)]


def _sign(message: str) -> str:
    return f"{message}:{_ord_sum(message) % 100000:05d}"


def _verify(token: str, message: str) -> bool:
    return token == _sign(message)


# --------------------------------------------------------------------------
# task registry
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class CanaryTask:
    task_id: str
    capability: str
    golden: str
    run: Callable[[], str]
    timeout_s: float = DEFAULT_TIMEOUT_S


def _file_io_roundtrip() -> str:
    with tempfile.T