#!/usr/bin/env python3
"""
Canary regression suite.

Runs on every deploy and daily at 06:00 (see .github/workflows/canary.yml and
deploy/hooks/post_deploy.sh). It:

  1. selects the 25 highest-seen_count task signatures from knowledge/entries.yaml
  2. freezes their inputs as fixtures in tests/canary/fixtures/
  3. appends 5 hand-written edge-case recipes (CANARY_EDGE_CASES)
  4. executes each recipe in a sandbox, recording output shapes, QualityScore
     and tool-call signatures
  5. asserts output schema validity, QualityScore >= 80, and latency within
     1.5x of the recorded baseline
  6. writes results to reports/canary/<date>.json
  7. exits non-zero on any regression so the deploy hook blocks the release

Usage:
    sysctl canary run                       # run suite; non-zero exit blocks deploy
    sysctl canary report                    # summarise the latest report
    sysctl canary run --update-baseline     # re-freeze fixtures + baseline
    sysctl canary run --limit 5 --verbose
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

try:
    import yaml  # PyYAML
except ImportError:  # pragma: no cover
    yaml = None

REPO_ROOT = Path(__file__).resolve().parent.parent
ENTRIES_PATH = REPO_ROOT / "knowledge" / "entries.yaml"
BASELINE_PATH = REPO_ROOT / "tests" / "canary_baseline.json"
FIXTURE_DIR = REPO_ROOT / "tests" / "canary" / "fixtures"
REPORT_DIR = REPO_ROOT / "reports" / "canary"

TOP_N_SIGNATURES = 25
QUALITY_SCORE_MIN = 80
LATENCY_FACTOR = 1.5  # fail when p95 exceeds 1.5x the recorded baseline
SANDBOX_TIMEOUT_S = 30.0
SANDBOX_ROOT = REPO_ROOT / ".canary_sandbox"

# --------------------------------------------------------------------------
# Hand-written edge cases (5). These are not derived from entries.yaml.
# --------------------------------------------------------------------------
CANARY_EDGE_CASES: List[Dict[str, Any]] = [
    {
        "id": "edge-empty-context",
        "intent_class": "__edge__",
        "prompt": "",
        "context": {},
        "expect_tools": [],
        "note": "empty prompt + empty context must not raise or call tools",
    },
    {
        "id": "edge-unicode-overflow",
        "intent_class": "__edge__",
        "prompt": "summarize " + "🚀" * 4096,
        "context": {"locale": "ja"},
        "expect_tools": ["tokenizer.encode"],
        "note": "4k multibyte chars; guard truncation",
    },
    {
        "id": "edge-tool-error",
        "intent_class": "__edge__",
        "prompt": "fetch https://example.invalid/404",
        "context": {"retry": 3},
        "expect_tools": ["http.get", "error.wrap"],
        "note": "tool raises; signature must include error.wrap",
    },
    {
        "id": "edge-cyclic-context",
        "intent_class": "__edge__",
        "prompt": "explain the dependency",
        "context": {"a": {"b": {"a": "cycle"}}},
        "expect_tools": ["graph.walk"],
        "note": "self-referential context must terminate",
    },
    {
        "id": "edge-tool-storm",
        "intent_class": "__edge__",
        "prompt": "compare all 500 entries",
        "context": {"max_tools": 500},
        "expect_tools": ["entries.iter", "diff.compute"],
        "note": "tool-call budget cap must hold at 500",
    },
]


# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------
@dataclass
class RunResult:
    recipe_id: str
    intent_class: str
    ok: bool
    output_shape: Dict[str, Any]
    tool_calls: List[str]
    latency_ms: float
    quality_score: float
    error: Optional[str] = None
    notes: str = ""


@dataclass
class SuiteResult:
    started_at: str
    finished_at: str
    duration_s: float
    results: List[RunResult] = field(default_factory=list)
    failures: List[str] = field(default_factory=list)
    baseline_updated: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_s": round(self.duration_s, 3),
            "pass": not self.failures,
            "failures": self.failures,
            "baseline_updated": self.baseline_updated,
            "thresholds": {
                "quality_score_min": QUALITY_SCORE_MIN,
                "latency_factor": LATENCY_FACTOR,
            },
            "summary": {
                "total": len(self.results),
                "passed": sum(1 for r in self.results if r.ok),
                "failed": sum(1 for r in self.results if not r.ok),
                "p95_latency_ms": p95([r.latency_ms for r in self.results]),
                "min_quality_score": min(
                    (r.quality_score for r in self.results),