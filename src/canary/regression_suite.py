#!/usr/bin/env python3
"""
Canary regression suite.

Runs on every deploy and every 6 hours (see .github/workflows/canary.yml and
deploy/hooks/post_deploy.sh). It:

  1. selects the 20 highest-frequency intent_class recipes from knowledge/entries.yaml
  2. appends 5 hand-written edge-case recipes (CANARY_EDGE_CASES)
  3. executes each recipe in a sandbox, recording output shapes and
     tool-call signatures
  4. diffs the result against tests/canary_baseline.json
  5. fails the run on any signature mismatch, any new unexpected tool call,
     or a >25% p95 latency regression
  6. writes results to reports/canary_<date>.json

Usage:
    python tests/canary_regression.py                 # check against baseline
    python tests/canary_regression.py --update-baseline
    python tests/canary_regression.py --limit 5 --verbose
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
REPORT_DIR = REPO_ROOT / "reports"

TOP_N_INTENT_CLASSES = 20
LATENCY_REGRESSION_THRESHOLD = 0.25  # 25% p95 regression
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
            "summary": {
                "total": len(self.results),
                "passed": sum(1 for r in self.results if r.ok),
                "failed": sum(1 for r in self.results if not r.ok),
                "p95_latency_ms": p95([r.latency_ms for r in self.results]),
            },
            "results": [r.__dict__ for r in self.results],
        }


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def p95(values: Sequence[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1)))))
    return float(ordered[idx])


def shape_of(value: Any) -> Any:
    """Structural fingerprint of a value: types + container shapes, no data."""
    if isinstance(value, dict):
        return {"__type__": "object", "keys": sorted(map(str, value.keys()))}
    if isinstance(value, (list, tuple)):
        return {"__type__": "array", "len": len(value), "item": shape_of(value[0]) if value else None}
    if isinstance(value, str):
        return {"__type__": "string", "len_bucket": min(64, (len(value) // 64) * 64)}
    if isinstance(value, bool):
        return {"__type__": "bool"}
    if isinstance(value, (int, float)):
        return {"__type__": "number"}
    if value is None:
        return {"__type__": "null"}
    return {"__type__": type(value).__name__}


def load_entries() -> List[Dict[str, Any]]:
    if yaml is None:
        raise SystemExit("PyYAML is required to read knowledge/entries.yaml")
    with ENTRIES_PATH.open("r", encoding="utf-8") as fh:
        doc = yaml.safe_load(fh) or {}
    entries = doc.get("entries") if isinstance(doc, dict) else doc
    return list(entries or [])


def select_top_recipes(entries: Iterable[Dict[str, Any]], n: int = TOP_N_INTENT_CLASSES) -> List[Dict[str, Any]]:
    """Pick the n highest-frequency intent_class recipes."""
    freq: Dict[str, int] = {}
    for e in entries:
        ic = str(e.get("intent_class", "__unknown__"))
        freq[ic] = freq.get(ic, 0) + int(e.get("frequency", e.get("count", 1)) or 1)
    ranked = sorted(freq.items(), key=lambda kv: (-kv[1], kv[0]))[:n]
    keep = {ic for ic, _ in ranked}
    selected = [e for e in entries if str(e.get("intent_class", "__unknown__")) in keep]
    selected.sort(key=lambda e: (-freq[str(e.get("intent_class"))], str(e.get("id", ""))))
    return selected[:n]


def sandbox_run(recipe: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str], float, Optional[str]]:
    """Execute a recipe in the sandbox; return (output, tool_calls