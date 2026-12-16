"""Golden-task regression harness.

`capture(task_record)` snapshots a successful run's prompt, tool sequence and
final artifact hash into `tests/regression/fixtures/<intent_signature>.json`
(capped at 50 fixtures, LRU evicted by `last_success`).

`pytest tests/regression/test_golden.py` replays every fixture against the
current agent in dry-run mode and asserts the tool sequence matches and the
artifact hash is stable.  Pass `--live` to actually execute the tools.

    make regression        # dry-run replay
    make regression LIVE=1 # real execution
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

import pytest

FIXTURE_DIR = Path(__file__).parent / "fixtures"
MAX_FIXTURES = 50


# --------------------------------------------------------------------------
# fixture model
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class GoldenFixture:
    intent_signature: str
    prompt: str
    tool_sequence: tuple[str, ...]
    artifact_hash: str
    last_success: float
    meta: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> "GoldenFixture":
        raw = json.loads(path.read_text())
        return cls(
            intent_signature=raw["intent_signature"],
            prompt=raw["prompt"],
            tool_sequence=tuple(raw["tool_sequence"]),
            artifact_hash=raw["artifact_hash"],
            last_success=float(raw.get("last_success", 0.0)),
            meta=raw.get("meta", {}),
        )

    def dump(self) -> dict[str, Any]:
        return {
            "intent_signature": self.intent_signature,
            "prompt": self.prompt,
            "tool_sequence": list(self.tool_sequence),
            "artifact_hash": self.artifact_hash,
            "last_success": self.last_success,
            "meta": self.meta,
        }


def intent_signature(prompt: str, tool_sequence: Sequence[str]) -> str:
    digest = hashlib.sha256(
        ("\x00".join([prompt.strip(), *tool_sequence])).encode()
    ).hexdigest()
    return digest[:16]


def artifact_hash(payload: bytes | str) -> str:
    data = payload.encode() if isinstance(payload, str) else payload
    return hashlib.sha256(data).hexdigest()


# --------------------------------------------------------------------------
# capture
# --------------------------------------------------------------------------
def capture(task_record: dict[str, Any]) -> Path:
    """Snapshot a successful run.

    Required keys: ``prompt``, ``tool_sequence``, ``artifact`` (bytes/str),
    optionally ``last_success`` (epoch seconds) and ``meta``.
    """
    if not task_record.get("success", True):
        raise ValueError("capture() requires a successful task_record")

    prompt = task_record["prompt"]
    tool_sequence = tuple(task_record["tool_sequence"])
    fixture = GoldenFixture(
        intent_signature=task_record.get(
            "intent_signature"
        )
        or intent_signature(prompt, tool_sequence),
        prompt=prompt,
        tool_sequence=tool_sequence,
        artifact_hash=artifact_hash(task_record["artifact"]),
        last_success=float(
            task_record.get("last_success", time.time())
        ),
        meta=task_record.get("meta", {}),
    )

    FIXTURE_DIR.mkdir(parents=True, exist_ok=True)
    path = FIXTURE_DIR / f"{fixture.intent_signature}.json"
    path.write_text(json.dumps(fixture.dump(), indent=2, sort_keys=True))
    _enforce_lru_cap()
    return path


def _enforce_lru_cap() -> None:
    fixtures = sorted(FIXTURE_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime)
    for stale in fixtures[: max(0, len(fixtures) - MAX_FIXTURES)]:
        stale.unlink()


def all_fixtures() -> list[GoldenFixture]:
    if not FIXTURE_DIR.is_dir():
        return []
    return [
        GoldenFixture.load(p)
        for p in sorted(FIXTURE_DIR.glob("*.json"))
    ]


# --------------------------------------------------------------------------
# pytest wiring
# --------------------------------------------------------------------------
def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--live",
        action="store_true",
        default=False,
        help="execute tools for real instead of dry-run replay",
    )


def _live(request: pytest.FixtureRequest) -> bool:
    return bool(request.config.getoption("--live"))


@pytest.mark.regression
@pytest.mark.parametrize(
    "fixture",
    all_fixtures(),
    ids=lambda f: f.intent_signature,
)
def test_golden_task_replay(fixture: GoldenFixture, request: pytest.FixtureRequest) -> None:
    from agent import run_agent  # local import: agent may be heavy

    result = run_agent(
        fixture.prompt,
        dry_run=not _live(request),
    )

    assert [s.name for s in result.tool_calls] == list(fixture.tool_sequence), (
        f"tool sequence drift for {fixture.intent_signature}"
    )
    assert result.artifact_hash == fixture.artifact_hash, (
        f"artifact hash drift for {fixture.intent_signature}"
    )

    if _live(request):
        capture(
            {
                "prompt": fixture.prompt,
                "tool_sequence": fixture.tool_sequence,
                "artifact": result.artifact,
                "intent_signature": fixture.intent_signature,
                "meta": fixture.meta,
            }
        )