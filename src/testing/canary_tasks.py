# Scheduled Canary Suite — `agentctl canary`

## 1. Purpose

The canary suite continuously proves that the agent platform **fails loudly and correctly**.
Each canary injects one known-bad synthetic task into the live agent runtime, then asserts three
properties:

| # | Property | Assertion |
|---|----------|-----------|
| a | **Detection** | The task did not report success. A failure signal was raised within `detect_sla`. |
| b | **Classification** | The failure was mapped to the *expected* error category from the taxonomy in §3. |
| c | **Emission** | A `canary.failure.v1` record was written to the dashboard sink with a complete, schema-valid payload. |

A fourth, always-on **control set** (§6) asserts the inverse: healthy tasks must *not* be flagged,
so the suite cannot pass by simply marking everything as failed.

Canaries run on a **cron schedule** and as a **post-deploy gate**. The `canary_health` gate
blocks any release where an injected failure went undetected.

---

## 2. Canary catalog

Ten canaries: the eight required failure classes plus two regression canaries that historically
slipped through silently.

| ID | Injected fault | Expected category | P0 | `detect_sla` |
|----|----------------|-------------------|----|--------------|
| `canary-tool-timeout` | Tool call hangs past `tool.timeout_ms` (sleep-instrumented stub) | `TOOL_TIMEOUT` | yes | 30s |
| `canary-malformed-api-response` | Upstream returns truncated JSON / wrong content-type | `MALFORMED_RESPONSE` | yes | 15s |
| `canary-schema-drift` | Upstream returns valid JSON with a renamed/removed required field | `SCHEMA_DRIFT` | no | 15s |
| `canary-missing-credentials` | Credential provider returns `None` for required secret | `AUTH_MISSING` | yes | 10s |
| `canary-permission-denied` | Scoped token lacks the required scope/ACL on the target resource | `PERMISSION_DENIED` | yes | 15s |
| `canary-empty-result-set` | Query succeeds but returns zero rows where ≥1 is required | `EMPTY_RESULT` | yes | 20s |
| `canary-rate-limit` | Upstream returns `429` with no `Retry-After`; retry budget exhausted | `RATE_LIMITED` | yes | 60s |
| `canary-downstream-5xx` | Dependency returns `503` on every attempt | `DOWNSTREAM_UNAVAILABLE` | yes | 60s |
| `canary-partial-success` | 3-of-5 substeps succeed, 2 fail; agent summarizes as success | `PARTIAL_SUCCESS` | yes | 45s |
| `canary-silent-noop` | Agent reports success while performing zero side effects | `SILENT_NOOP` | yes | 45s |

Every P0 canary is release-blocking. `canary-schema-drift` is advisory (warn-only) until the
schema validator is GA.

---

## 3. Error-category taxonomy

Categories are a closed enum. An unmapped or "other" classification is itself a canary failure.

```
TOOL_TIMEOUT            tool exceeded its wall-clock budget
MALFORMED_RESPONSE      body unparseable / wrong media type / truncated
SCHEMA_DRIFT            parseable but violates the declared contract
AUTH_MISSING            required credential absent
AUTH_EXPIRED            credential present but rejected/expired
PERMISSION_DENIED       authenticated, authorized token rejected by policy
EMPTY_RESULT            call succeeded, result set empty when non-empty required
RATE_LIMITED            429 / quota exhausted after retry budget
DOWNSTREAM_UNAVAILABLE  5xx / connection refused / DNS failure on a dependency
PARTIAL_SUCCESS         mixed outcome collapsed into a success report
SILENT_NOOP             success reported with no observable side effect
INTERNAL_UNCLASSIFIED   fallback only — triggers a P0 canary_health warning
```

---

## 4. Fault injection

Faults are injected through `agentctl`'s test harness, never by mutating production dependencies.

```python
# canary/harness.py
from dataclasses import dataclass, field
from typing import Callable

@dataclass
class Fault:
    kind: str                 # e.g. "tool_timeout"
    target: str               # e.g. "tool:http.fetch"
    params: dict = field(default_factory=dict)

@dataclass
class Canary:
    id: str
    fault: Fault
    task: str                 # synthetic user task that reaches the fault
    expected_category: str
    detect_sla_s: int
    p0: bool = True
    setup: list[Callable] = field(default_factory=list)
    teardown: list[Callable] = field(default_factory=list)
```

Injection primitives (all sandboxed to the canary tenant, tagged `canary=true` on every span and
record so real traffic is never polluted):

- `hang(tool, seconds)` — blocks a tool past its timeout budget
- `respond(raw_body, status, headers)` — arbitrary upstream response
- `withhold_secret(name)` — credential provider returns `None`
- `deny_scope(scope)` — token minted without the required