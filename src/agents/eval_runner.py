"""evals — regression suite runner.

Adds the `eval run --suite regression` command: replays the 20 highest-frequency
task signatures (ranked by `prompt_hash` occurrence in the knowledge base) against
the current model/prompt version, scores output schema validity and latency, and
diffs the result against the previous run's stored baseline in
`evals/baseline.json`.
"""

from __future__ import annotations

import json
import statistics
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

BASELINE_PATH = Path("evals/baseline.json")
SIGNATURE_LIMIT = 20
LATENCY_P95_BUDGET_MS = 4000
SCHEMA_VALIDITY_FLOOR = 0.95


# --------------------------------------------------------------------------- #
# Signature selection
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class TaskSignature:
    prompt_hash: str
    task_type: str
    prompt: str
    expected_schema: Mapping[str, Any]
    frequency: int


def top_signatures(knowledge_base: Iterable[Mapping[str, Any]],
                   limit: int = SIGNATURE_LIMIT) -> list[TaskSignature]:
    """Return the `limit` highest-frequency task signatures by prompt_hash."""
    counts: dict[str, list[Mapping[str, Any]]] = {}
    for entry in knowledge_base:
        counts.setdefault(entry["prompt_hash"], []).append(entry)

    ranked = sorted(counts.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:limit]
    return [
        TaskSignature(
            prompt_hash=prompt_hash,
            task_type=entries[0]["task_type"],
            prompt=entries[0]["prompt"],
            expected_schema=entries[0]["expected_schema"],
            frequency=len(entries),
        )
        for prompt_hash, entries in ranked
    ]


# --------------------------------------------------------------------------- #
# Scoring
# --------------------------------------------------------------------------- #
@dataclass
class SignatureResult:
    prompt_hash: str
    task_type: str
    frequency: int
    schema_valid: bool
    latency_ms: float
    error: str | None = None


@dataclass
class SuiteResult:
    model: str
    prompt_version: str
    ran_at: str
    results: list[SignatureResult] = field(default_factory=list)

    @property
    def schema_validity(self) -> float:
        if not self.results:
            return 0.0
        return sum(r.schema_valid for r in self.results) / len(self.results)

    @property
    def latency_p95_ms(self) -> float:
        latencies = sorted(r.latency_ms for r in self.results)
        if not latencies:
            return 0.0
        idx = min(len(latencies) - 1, int(round(0.95 * (len(latencies) - 1))))
        return latencies[idx]

    @property
    def latency_mean_ms(self) -> float:
        return statistics.fmean(r.latency_ms for r in self.results) if self.results else 0.0


def run_suite(signatures: Sequence[TaskSignature], *, model: str, prompt_version: str,
              invoke: Any) -> SuiteResult:
    """Replay each signature against the current model/prompt version."""
    result = SuiteResult(
        model=model,
        prompt_version=prompt_version,
        ran_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )
    for sig in signatures:
        started = time.perf_counter()
        error: str | None = None
        valid = False
        try:
            output = invoke(sig.prompt, model=model, prompt_version=prompt_version)
            valid = validate_schema(output, sig.expected_schema)
        except Exception as exc:  # noqa: BLE001 - recorded, not raised
            error = f"{type(exc).__name__}: {exc}"
        result.results.append(
            SignatureResult(
                prompt_hash=sig.prompt_hash,
                task_type=sig.task_type,
                frequency=sig.frequency,
                schema_valid=valid,
                latency_ms=(time.perf_counter() - started) * 1000,
                error=error,
            )
        )
    return result


def validate_schema(output: Any, schema: Mapping[str, Any]) -> bool:
    """Minimal schema check: required keys and declared types."""
    if not isinstance(output, Mapping):
        return False
    for key, expected in schema.items():
        if key not in output:
            return False
        if expected is not None and not isinstance(output[key], expected):
            return False
    return True


# --------------------------------------------------------------------------- #
# Baseline diffing
# --------------------------------------------------------------------------- #
def load_baseline(path: Path = BASELINE_PATH) -> dict[str, Any] | None:
    if not path.exists():
        return None
    return json.loads(path.read_text())


def diff_against_baseline(current: SuiteResult,
                          baseline: Mapping[str, Any] | None) -> list[str]:
    if baseline is None:
        return ["no baseline found — first run recorded as new baseline"]

    notes: list[str] = []
    if baseline.get("model") != current.model or baseline.get("prompt_version") != current.prompt_version:
        notes.append(
            f"version change: {baseline.get('model')}@{baseline.get('prompt_version')}"
            f" -> {current.model}@{current.prompt_version}"
        )

    delta_validity = current.schema_validity - float(baseline.get("schema_validity", 0.0))
    if abs(delta_validity) > 1e-9:
        notes.append(f"schema_validity {delta_validity:+.4f}")
    if current.schema_validity < SCHEMA_VALIDITY_FLOOR:
        notes.append(f"schema_validity {current.schema_validity:.4f} < floor {SCHEMA_VALIDITY_FLOOR}")

    delta_p95 = current.latency_p95_ms - float(baseline.get("latency_p95_ms", 0.0))
    if delta_p95 > 0:
        notes.append(f"latency_p95 {delta_p95:+.1f}ms")
    if current.latency_p95_ms > LATENCY_P95_BUDGET_MS:
        notes.append(f"latency_p95 {current.latency_p95_ms:.1f}ms > budget {LATENCY_P95_BUDGET_MS}ms")

    previous = {r["prompt_hash"]: r for r in baseline.get("results", [])}
    for r in current.results:
        prev = previous.get(r.prompt_hash)
        if prev is None:
            notes.append(f"new signature {r.prompt_hash}")
        elif prev.get("schema_valid") and not r.schema_valid:
            notes.append(f"regression {r.prompt_hash} ({r.task_type}) schema invalid")
    for prompt_hash in previous.keys() - {r.prompt_hash for r in current.results}:
        notes.append(f"signature dropped from corpus {prompt_hash}")
    return notes


def write_baseline(result: SuiteResult, path: Path = BASELINE_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "model": result.model,
        "prompt_version": result.prompt_version,
        "ran_at": result.ran_at,
        "schema_validity": result.schema_validity,
        "latency_p95_ms": result.latency_p95_ms,
        "latency_mean_ms": result.latency_mean_ms,
        "results": [asdict(r) for r in result.results],
    }
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")


# --------------------------------------------------------------------------- #
# Command entrypoint: eval run --suite regression
# ----------------------------------------------------------------