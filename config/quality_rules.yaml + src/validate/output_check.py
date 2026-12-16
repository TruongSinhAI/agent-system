```yaml
# config/quality_rules.yaml
# Per-task-type output contracts. A task that executes successfully but violates
# its contract is recorded as status='degraded' (not 'failed') and retried once
# with the violation text appended to the prompt.
schema_version: 1

defaults:
  min_length: 1
  max_length: 20000
  required_fields: []
  enum_fields: {}
  strip_whitespace: true

task_types:

  code_generation:
    schema_version: 1
    min_length: 10
    max_length: 40000
    required_fields:
      - language
      - code
    enum_fields:
      language: [python, javascript, typescript, go, rust, java, sql, bash]
    forbid_patterns:
      - "TODO: implement"
      - "\\bpass\\s*$"

  summarization:
    schema_version: 1
    min_length: 40
    max_length: 4000
    required_fields:
      - summary
    enum_fields:
      style: [terse, standard, detailed]
    forbid_patterns:
      - "(?i)as an ai"

  data_extraction:
    schema_version: 1
    min_length: 2
    max_length: 20000
    required_fields:
      - records
    enum_fields:
      format: [json, csv, table]
    record_schema:
      required_fields: [id, value]
      min_records: 1
      max_records: 5000

  classification:
    schema_version: 1
    min_length: 1
    max_length: 200
    required_fields:
      - label
      - confidence
    enum_fields:
      label: [positive, negative, neutral, mixed]
    numeric_ranges:
      confidence: { min: 0.0, max: 1.0 }

  translation:
    schema_version: 1
    min_length: 1
    max_length: 40000
    required_fields:
      - translation
      - target_lang
    enum_fields:
      target_lang: [en, es, fr, de, pt, ja, zh, hi]

  tool_call:
    schema_version: 1
    min_length: 2
    max_length: 8000
    required_fields:
      - tool
      - arguments
    enum_fields:
      tool: [search, read_file, write_file, run_shell, http_get]

retry:
  max_attempts: 1            # one retry after a contract violation
  append_violation_to_prompt: true
  prompt_prefix: "Output contract violation — fix and re-emit:"

metrics:
  # Emitted to the metrics layer introduced in item 3.
  namespace: task_quality
  counters:
    - contract_violations_total
    - degraded_total
    - degraded_retried_total
    - degraded_recovered_total
    - contract_passed_total
  dimensions: [task_type, violation_code]
```

```python
"""Post-execution output-contract validation.

A task that passes execution but violates its per-task-type output contract is
recorded as status='degraded' with the specific violation, and is retried once
with the violation text appended to the prompt. Degraded counts are emitted to
the metrics layer from item 3.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

import yaml

CONTRACT_PATH = Path("config/quality_rules.yaml")

VIOLATION_MISSING_FIELD = "missing_required_field"
VIOLATION_TOO_SHORT = "below_min_length"
VIOLATION_TOO_LONG = "above_max_length"
VIOLATION_BAD_ENUM = "enum_violation"
VIOLATION_BAD_RANGE = "range_violation"
VIOLATION_FORBIDDEN = "forbidden_pattern"
VIOLATION_BAD_SCHEMA = "schema_version_mismatch"
VIOLATION_RECORD_SCHEMA = "record_schema_violation"


@dataclass(frozen=True)
class Violation:
    code: str
    field: str | None
    detail: str

    def as_prompt_text(self) -> str:
        where = f" field={self.field}" if self.field else ""
        return f"[{self.code}{where}] {self.detail}"


@dataclass
class ContractResult:
    ok: bool
    violations: list[Violation] = field(default_factory=list)

    @property
    def text(self) -> str:
        return " ".join(v.as_prompt_text() for v in self.violations)


class ContractLoader:
    """Loads and caches config/quality_rules.yaml."""

    def __init__(self, path: Path = CONTRACT_PATH) -> None:
        self._path = path
        self._rules: dict[str, Any] | None = None

    def load(self) -> dict[str, Any]:
        if self._rules is None:
            self._rules = yaml.safe_load(self._path.read_text()) or {}
        return self._rules

    def contract_for(self, task_type: str) -> dict[str, Any]:
        rules = self.load()
        defaults = rules.get("defaults", {}) or {}
        specific = (rules.get("task_types", {}) or {}).get(task_type, {}) or {}
        merged = dict(defaults)
        merged.update(specific)
        merged["enum_fields"] = {**defaults.get("enum_fields", {}), **specific.get("enum_fields", {})}
        merged["required_fields"] = list(
            dict.fromkeys([*specific.get("required_fields", []), *defaults.get("required_fields", [])])
        )
        return merged


def check_contract(output: Any, contract: Mapping[str, Any]) -> ContractResult:
    violations: list[Violation] = []

    text = output if isinstance(output, str) else _stringify(output)

    if contract.get("strip_whitespace", True):
        text = text.strip()

    min_len = int(contract.get("min_length", 1))
    max_len = int(contract.get("max_length", 20000))
    if len(text) < min_len:
        violations.append(Violation(VIOLATION_TOO_SHORT, None, f"length {len(text)} < min {min_len}"))
    if len(text) > max_len:
        violations.append(Violation(VIOLATION_TOO_LONG, None, f"length {len(text)} > max {max_len}"))

    for pattern in contract.get("forbid_patterns", []) or []:
        if re.search(pattern, text, re.MULTILINE):
            violations.append(Violation(VIOLATION_FORBIDDEN, None, f"matched forbidden pattern {pattern!r}"))

    payload = output if isinstance(output, Mapping) else None

    if payload is not None:
        expected_version = contract.get("schema_version")
        got_version = payload.get("schema_version")
        if expected_version is not None and got_version != expected_version:
            violations.append(
                Violation(VIOLATION_BAD_SCHEMA, "schema_version",
                          f"expected {expected_version}, got {got_version!r}")
            )

        for name in contract.get("required_fields", []) or []:
            if name not in payload or payload[name] in (None, ""):
                violations.append(Violation(VIOLATION_MISSING_FIELD, name, "required field absent or empty"))

        for name, allowed in (contract.get("enum_fields", {}) or {}).items():
            if name in payload and payload[name] not in allowed:
                violations.append(
                    Violation(VIOLATION_BAD_ENUM, name, f"{payload[name]!r} not in {list(allowed)}")
                )

        for name, bounds in (contract.get("numeric_ranges", {}) or {}).items():
            value = payload.get(name)
            if isinstance(value, (int, float)):
                if value < bounds["min"] or value > bounds["max"]:
                    violations.append(
                        Violation(VIOLATION_BAD_RANGE, name, f"{value} outside [{bounds['