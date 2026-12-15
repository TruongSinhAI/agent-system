# Canary: Scheduled Synthetic-Task Suite

Deterministic, low-cost self-checks that run on a schedule to distinguish
**environmental regression** from **user-facing task failure**.

---

## 1. Purpose

The system executes user tasks against a live toolchain (LLM providers,
databases, filesystems, network egress, third-party APIs). When something
breaks, there is no way to tell whether:

- the environment regressed (expired credential, rate limit, provider outage,
  missing binary, clock skew), or
- the user's task was genuinely hard / ambiguous / mis-specified.

Canary answers that question by running a fixed battery of **synthetic tasks**
whose expected outputs are known exactly. If canaries pass, the environment is
healthy and a user-facing failure is attributable to the task itself. If
canaries fail, every concurrent user failure is reclassified as an
*environmental regression*.

---

## 2. Design principles

| Principle | Rationale |
|---|---|
| **Deterministic** | Fixed inputs, fixed seeds, temperature 0, pinned tool versions. Any non-determinism is asserted as a *tolerance*, never as a free pass. |
| **Low cost** | Whole suite budget ≤ 20 tasks, ≤ ~2k tokens, ≤ 15s wall clock. Runs hourly without materially affecting spend. |
| **Fast-fail isolation** | Each task is independent; one hang cannot block the rest (per-task timeout). |
| **Append-only history** | `logs/canary.jsonl` — one JSON object per task execution. Never rewritten, so streaks are recomputable. |
| **Separate failure taxonomy** | Canary failures emit `environmental_regression`, never `task_failed`. |

---

## 3. CLI

### 3.1 `canary run`

```
canary run [--suite <name>] [--json] [--quiet] [--filter <glob>] [--no-emit]
```

| Flag | Default | Meaning |
|---|---|---|
| `--suite` | `default` | Suite name from `canary/suites/*.json`. `default` is the hourly suite. |
| `--json` | off | Emit a machine-readable run summary on stdout. |
| `--quiet` | off | Suppress per-task progress lines. |
| `--filter` | none | Run only tasks matching a glob (e.g. `--filter 'llm.*'`). |
| `--no-emit` | off | Log results but do not publish events (useful for local debugging). |

Exit codes:

```
0  all tasks passed
1  one or more tasks failed
2  suite could not be loaded / runner error
```

Example:

```
$ canary run --suite default
canary: suite=default tasks=14 duration=6.2s budget=15s

  ✓ llm.echo_exact            42ms   tokens=11
  ✓ llm.json_schema           190ms  tokens=88
  ✓ db.roundtrip_insert       31ms
  ✓ fs.tmpfile_write_read     4ms
  ✓ net.dns_resolve           12ms
  ✗ tool.web_search_availability  timeout after 5000ms
      expected: available=true
      actual:   available=false (ECONNREFUSED search-gateway:9411)

14 passed, 1 failed, 0 skipped
event: environmental_regression  reason=tool_unavailable  task=tool.web_search_availability
logs/canary.jsonl: appended 15 records
```

### 3.2 `canary status`

```
canary status [--suite <name>] [--json] [--streak-days <n>]
```

Output:

```
$ canary status
suite: default            schedule: 7 * * * *   (hourly at :07)

last run          2024-05-14T09:07:03Z  (4m 12s ago)
last result       FAIL  13/14 passed
last failure      tool.web_search_availability  timeout after 5000ms
consecutive passes 0        (previous streak: 166 runs / 4d 6h)
7-day pass streak 3d 22h    166/168 runs passed
7-day window      98.8% pass rate   2 failures   0 environmental incidents open

open incidents:
  ENV-2f41c  tool.web_search_availability  opened 09:07:03Z  age 4m
```

`--json` returns the same data as a single object (see §6.2).

---

## 4. Suite definition

Suites are declarative JSON so they can be reviewed in diffs and loaded by the
scheduler without code changes.

`canary/suites/default.json`:

```json
{
  "name": "default",
  "schedule": "7 * * * *",
  "budget": { "max_tasks": 20, "max_wall_clock_s": 15, "max_tokens": 2000 },
  "on_failure": {
    "emit": "environmental_regression",
    "open_incident_after": 1,
    "classify_user_failures": true
  },
  "tasks": [
    { "id": "llm.echo_exact",            "kind": "llm",  "assert": "exact",     "timeout_ms": 8000 },
    { "id": "llm.json_schema",           "kind": "llm",  "assert": "schema",    "timeout_ms": 8000 },
    { "id": "llm.tool_call_shape",       "kind": "llm",  "assert": "shape",     "timeout_ms": 8000 },
    { "id": "llm.refusal_stability",     "kind": "llm",  "assert": "contains",  "timeout_ms": 8000 },
    { "id": "db.health",                 "kind": "db",   "assert": "eq",        "timeout_ms": 2000 },
    { "id": "db.roundtrip_insert",       "kind": "db",   "assert": "eq",        "timeout_ms": 3000 },
    { "id": "db.txn_rollback",           "kind": "db",   "assert": "eq",        "timeout_ms": 3000 },
    { "id": "cache.get_set",             "kind": "cache","assert": "eq",        "timeout_ms": 1500 },
    { "id": "fs.tmpfile_write_read",     "kind": "fs",   "assert": "eq",        "timeout_ms": 1500 },
    { "id": "fs.disk_space_floor",       "kind": "fs",   "assert": "gte",       "timeout_ms": 1000 },
    { "id": "net.dns_resolve",           "kind": "net",  "assert": "available", "timeout_ms": 3000 },
    { "id": "net.egress_https",          "kind": "net",  "assert": "status_200","timeout_ms": 5000 },
    { "id": "tool.registry_load",        "kind": "tool", "assert": "eq",        "timeout_ms": 2000 },
    { "id": "tool.web_search_availability","kind":"tool","assert": "available", "timeout_ms": 5000 },
    { "id": "sched.clock_skew",          "kind": "sys",  "assert": "lt",        "timeout_ms": 1000 }
  ]
}
```

### 4.1 Task kinds

| Kind | What it exercises | Cost |
|---|---|---|
| `llm` | Provider reachability, sampling determinism, structured-output conformance | ~10–200 tokens |
| `db` | Connection pool, round-trip latency, transactional semantics | negligible |
| `cache` | Read/write/evict path