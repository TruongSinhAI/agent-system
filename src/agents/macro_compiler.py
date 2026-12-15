"""Macro compiler.

Mines the agent's tool-call logs for recurring, highly reliable tool-call
sequences and compiles each one into a named, typed Python macro function.

Pipeline
--------
1. ``ToolCallLog``  -- parse JSONL tool-call logs into :class:`ToolCall` records.
2. ``MacroCompiler.mine()`` -- find tool sequences that occur ``>= 20`` times
   with a ``> 95%`` success rate.
3. ``MacroCompiler.compile()`` -- infer the observed argument pattern, emit a
   typed function (docstring + 3 example invocations) into ``macros/generated/``
   and register it in the planner's tool registry behind ``requires_review``.
4. ``agent macros list|promote|reject`` -- manage the review queue.

Example
-------
    $ agent macros compile --logs runs/*.jsonl
    $ agent macros list --status pending
    $ agent macros promote fetch_and_summarize
    $ agent macros reject fetch_and_summarize --reason "argument pattern drifted"
"""

from __future__ import annotations

import argparse
import ast
import json
import keyword
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple

__all__ = [
    "MIN_OCCURRENCES",
    "MIN_SUCCESS_RATE",
    "ToolCall",
    "ArgumentPattern",
    "MacroCandidate",
    "MacroSpec",
    "MacroQueue",
    "MacroCompiler",
    "compile_cli",
]

# --------------------------------------------------------------------------
# Thresholds / layout
# --------------------------------------------------------------------------

MIN_OCCURRENCES: int = 20
"""Minimum number of observed executions before a sequence becomes a candidate."""

MIN_SUCCESS_RATE: float = 0.95
"""Minimum success rate (exclusive) required to become a candidate."""

MAX_SEQUENCE_LEN: int = 5
"""Longest tool-call sequence considered."""

MIN_SEQUENCE_LEN: int = 2
"""Shortest tool-call sequence considered (single calls are not macros)."""

REQUIRED_ARG_COVERAGE: float = 1.0
OPTIONAL_ARG_COVERAGE: float