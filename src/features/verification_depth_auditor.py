Verification Depth Auditor

```python
#!/usr/bin/env python3
"""
Verification Depth Auditor
==========================

A 100.0% success rate with 0 failures across 7 days is a statistical signal worth
interrogating, not celebrating -- it usually means success criteria are shallow
rather than that the system is perfect.

This module classifies every task's terminal check into one of four verification
depth tiers, reports the distribution as a dashboard widget and in the daily
digest, flags task types whose runs terminate at shallow tiers, ranks the highest
risk blind spots by *unverified success volume*, and can enforce a declared
contract that requires deep (T3) verification before a task may be marked success.

Tiers
-----
T0  no assertion emitted
T1  exit code only
T2  output schema / parse validated
T3  semantic verification against expected artifact

CLI
---
    system audit --depth [--days N] [--top N] [--json] [--widget] [--digest]
    system audit --enforce --task-id <id> [--run-file runs.jsonl]

"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import IntEnum
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

__all__ = [
    "VerificationTier",
    "TerminalCheck",
    "TaskRun",
    "Contract",
    "TierCounts",
    "TaskTypeDepth",
    "AuditReport",
    "classify_check",
    "VerificationDepthAuditor",
    "ContractViolation",
    "main",
]


# --------------------------------------------------------------------------- #
# Tiers
# --------------------------------------------------------------------------- #
class VerificationTier(IntEnum):
    """Depth of the assertion that terminated a task run."""

    T0 = 0  # no assertion emitted
    T1 = 1  # exit code only
    T2 = 2  # output schema / parse validated
    T3 = 3  # semantic verification against expected artifact

    @property
    def label(self) -> str:
        return _TIER_LABELS[self]

    @property
    def short_label(self) -> str: