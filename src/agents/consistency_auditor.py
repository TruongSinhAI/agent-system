#!/usr/bin/env python3
"""Nightly consistency auditor.

Runs as:  python consistency_auditor.py --date yesterday

Clusters yesterday's traces by task-type signature (the normalized tool-call
sequence), then flags any cluster in which the same logical step was carried
out with different parameters, different file paths, or a different ordering
across traces.

Writes reports/inconsistencies_<date>.md listing every divergent cluster with
the two conflicting variants and a suggested canonical form.  Any cluster with
>= 3 occurrences additionally auto-emits a KB_CANDIDATE of kind 'procedure'
pinning the majority variant as canonical.
"""

import argparse
import json
import os
import re
from collections import Counter, defaultdict
from datetime import date, timedelta
from pathlib import Path

TRACE_DIR = Path("traces")
REPORT_DIR = Path("reports")
KB_CANDIDATE_DIR = Path("kb_candidates")

# Divergence thresholds
MIN_CLUSTER_OCCURRENCES_FOR_KB = 3
MAX_CONFLICTING_VARIANTS_SHOWN = 2


# --------------------------------------------------------------------------
# Date resolution
# --------------------------------------------------------------------------

def resolve_date(value: str) -> date:
    if value == "yesterday":
        return date.today() - timedelta(days=1)
    return date.fromisoformat(value)


# --------------------------------------------------------------------------
# Trace loading and signature normalization
# --------------------------------------------------------------------------

PATH_LIKE = re.compile(r"(?:[\w.\-]+/)+[\w.\-]+")


def normalize_step(step: dict) -> dict:
    """Reduce a tool call to its logical step identity."""
    return {
        "tool": step.get("tool", "<unknown>"),
        "params": _normalize_params(step.get("params", {})),
        "path": _normalize_path(step.get("path")),
    }


def _normalize_params(params: dict) -> dict:
    out = {}
    for key, val in sorted(params.items()):
        if isinstance(val, str):
            val = PATH_LIKE.sub("<path>", val)
        out[key] = val
    return out


def _normalize_path(path):
    if not path:
        return None
    return PATH_LIKE.sub("<path>", path)


def task_type_signature(trace: dict) -> str:
    """Normalized tool-call sequence used as the cluster key."""
    steps = [s["tool"] for s in trace.get("steps", [])]
    return "->".join(steps) or "<empty>"


def load_traces(day: date):
    path = TRACE_DIR / f"{day.isoformat()}.jsonl"
    if not path.exists():
        return []
    traces = []
    with path.open() as fh:
        for line in fh:
            line = line.strip()
            if line:
                traces.append(json.loads(line))
    return traces


# --------------------------------------------------------------------------
# Clustering and divergence detection
# --------------------------------------------------------------------------

def cluster(traces):
    clusters = defaultdict(list)
    for trace in traces:
        clusters[task_type_signature(trace)].append(trace)
    return clusters


def variant_of(trace: dict) -> tuple:
    """Hashable fingerprint of the concrete execution variant."""
    steps = [
        (s["tool"], json.dumps(s["params"], sort_keys=True), s["path"])
        for s in (normalize_step(x) for x in trace.get("steps", []))
    ]
    return tuple(steps)


def diff_reasons(a: tuple, b: tuple) -> list:
    reasons = []
    if len(a) != len(b):
        reasons.append("different ordering/length")
    for i, (sa, sb) in enumerate(zip(a, b)):
        if sa[0] != sb[0]:
            reasons.append(f"step {i}: different tool")
        elif sa[1] != sb[1]:
            reasons.append(f"step {i}: different parameters")
        elif sa[2] != sb[2]:
            reasons.append(f"step {i}: different file path")
    return reasons or ["divergent variant"]


def find_divergences(clusters):
    divergent = []
    for sig, traces in clusters.items():
        variants = Counter(variant_of(t) for t in traces)
        if len(variants) < 2:
            continue
        ranked = variants.most_common()
        pairs = []
        for (v1, c1), (v2, c2) in zip(ranked, ranked[1:]):
            pairs.append((v1, v2, c1, c2, diff_reasons(v1, v2)))
        divergent.append({
            "signature": sig,
            "occurrences": sum(variants.values()),
            "variants": ranked,
            "pairs": pairs,
        })
    return divergent


# --------------------------------------------------------------------------
# Canonical form suggestion
# --------------------------------------------------------------------------

def suggest_canonical(variant: tuple) -> list:
    return [f"{tool}({json.dumps(json.loads(p), sort_keys=True)})"
            + (f" @{path}" if path else "")
            for tool, p, path in variant]


# --------------------------------------------------------------------------
# KB candidate emission
# --------------------------------------------------------------------------

def emit_kb_candidates(divergent, day: date):
    emitted = []
    for entry in divergent:
        if entry["occurrences"] < MIN_CLUSTER_OCCURRENCES_FOR_KB:
            continue
        majority = entry["variants"][0][0]
        cand = {
            "kind": "procedure",
            "date": day.isoformat(),
            "signature": entry["signature"],
            "canonical": suggest_canonical(majority),
            "occurrences": entry["occurrences"],
            "pinned": "majority",
        }
        emitted.append(cand)
    if emitted:
        KB_CANDIDATE_DIR.mkdir(parents=True, exist_ok=True)
        out = KB_CANDIDATE_DIR / f"kb_candidates_{day.isoformat()}.jsonl"
        with out.open("w") as fh:
            for cand in emitted:
                fh.write(json.dumps(cand) + "\n")
    return emitted


# --------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------

def render_report(divergent, kb, day: date) -> str:
    lines = [f"# Inconsistencies {day.isoformat()}", ""]
    if not divergent:
        lines.append("No divergent clusters detected.")
    for entry in divergent:
        lines.append(f"## Cluster `{entry['signature']}`")
        lines.append(f"- occurrences: {entry['occurrences']}")
        lines.append(f"- distinct variants: {len(entry['variants'])}")
        for v1, v2, c1, c2, reasons in entry["pairs"][:MAX_CONFLICTING_VARIANTS_SHOWN]:
            lines.append("")
            lines.append(f"### Variant A (x{c1})")
            for step in suggest_canonical(v1):
                lines.append(f"- {step}")
            lines.append(f"### Variant B (x{c2})")
            for step in suggest_canonical(v2):
                lines.append(f"- {step}")
            lines.append(f"**Divergence:** {', '.join(reasons)}")
            lines.append("**Suggested canonical form:** "
                         + " -> ".join(suggest_canonical(v1)))
        lines.append("")
    if kb:
        lines.append("## Auto-emitted KB candidates")
        for cand in kb:
            lines.append(f"- {cand['kind']} pinned to majority for "
                         f"`{cand['signature']}` ({cand['occurrences']} occurrences)")
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default="yesterday")
    args = ap.parse_args()

    day = resolve_date(args.date)
    traces = load_traces(day)
    divergent = find_divergences(cluster(traces))
    kb = emit_kb_candidates(divergent, day)

    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    report = REPORT_DIR / f"in