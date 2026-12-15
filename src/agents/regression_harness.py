# Replay-Based Regression Harness

Status: proposed → implementable
Scope: `regression` subcommand, episode capture, golden store, sandbox re-execution, semantic diff, CI/deploy gate.

---

## 1. Purpose

Any change to a prompt, a model version, or a tool schema can silently degrade agent behaviour. Unit tests assert structure; they do not assert *behaviour*. This harness closes that gap by re-executing a representative sample of **real captured tasks** against the current configuration and comparing results to stored golden outputs.

```
regression run --sample 25 --window 7d
```

Behaviour contract:

1. Pull **25 representative real tasks** from the captured episode log over a **7-day window**.
2. **Re-execute** each task in a sandbox against the *current* prompt / model / tool-schema configuration.
3. **Diff** replayed output against the stored golden output using semantic similarity.
4. **Threshold**: a case passes at cosine similarity **≥ 0.85**.
5. Write a human-readable report to `reports/regression/<timestamp>.md` (plus a machine-readable sibling `.json`).
6. **Block deploy** if similarity drops below threshold on **more than 2 of 25 cases** (i.e. ≥ 3 failures).

---

## 2. Episode log capture

Capture is a prerequisite. Every completed agent episode is appended as JSONL.

`episodes/2025-06-14.jsonl`

```json
{
  "episode_id": "ep_01J9ZK4T7Q",
  "ts": "2025-06-14T09:31:22Z",
  "tenant": "acme",
  "config_fingerprint": {
    "prompts": "sha256:8f2c…",
    "model": "claude-sonnet-4-20250514",
    "tool_schemas": "sha256:1ab9…"
  },
  "input": {
    "message": "Summarise the last quarter's churn and open a Jira ticket for the top driver.",
    "attachments": [],
    "context": { "workspace": "ws_4412", "locale": "en-US" }
  },
  "trajectory": [
    { "step": 1, "tool": "analytics.query", "args": { "metric": "churn", "period": "Q1" } },
    { "step": 2, "tool": "jira.create_issue", "args": { "summary": "…" } }
  ],
  "output": {
    "final_message": "Churn rose 4.2% in Q1, driven primarily by…",
    "tool_calls": [ { "tool": "jira.create_issue", "result": { "key": "ACME-1921" } } ],
    "artifacts": []
  },
  "outcome": {
    "status": "success",
    "user_feedback": "positive",
    "latency_ms": 18422,
    "tokens": { "in": 9210, "out": 1104 },
    "cost_usd": 0.1042
  },
  "redaction": { "applied": true, "policy": "pii-v3" }
}
```

Capture rules:

- **Redaction before write.** PII/secret scrubbing (`pii-v3`) runs inline; an episode that fails redaction is quarantined to `episodes/_quarantine/` and never sampled.
- **Determinism markers.** `config_fingerprint` is recorded so we can attribute a regression to a specific config delta.
- **Retention.** Raw episodes 30 days; golden outputs 180 days; reports 365 days.

---

## 3. Representative sampling

Random sampling of 25 episodes is not representative enough — it will miss rare tool combinations. We use **stratified sampling with a recency window**.

Strata (each episode is bucketed by):

| Dimension | Buckets |
|---|---|
| Intent class | classifier label over `input.message` (12 classes) |
| Tool-set signature | sorted set of distinct tools invoked |
| Outcome | success / degraded / user-negative |
| Complexity | 1 / 2–4 / 5+ tool calls |

Selection algorithm (`regression/internal/sample.go`):

1. Filter episodes to `ts >= now - 7d` and `outcome.status != error` and redaction-clean.
2. Bucket by stratum key.
3. **Proportional allocation** per bucket, with a **floor of 1** for any bucket with ≥ 5 eligible episodes (so rare tool signatures are never dropped).
4. Fill to exactly 25 by largest-remainder allocation; overflow buckets are ranked by `tokens.in` descending (heavier tasks are more regression-sensitive).
5. Deduplicate near-identical inputs: embeddings are computed at capture time; any candidate with cosine > 0.97 to an already-selected episode is skipped and replaced by the next-ranked candidate.

`--window` accepts `7d`, `24h`, `30d`, or an absolute range `--from 2025-06-01 --to 2025-06-08`. `--sample` accepts any integer; the deploy gate is defined in terms of *fraction*, so non-25 sample sizes still gate correctly (see §7).

---

## 4. Golden output store

Golden outputs live in `goldens/`, keyed by a stable case ID.

```
goldens/
  reg_01J9ZK4T7Q/
    case.yaml          # input, stratum, tool-set signature, metadata
    golden.json        # expected output snapshot
    embeddings.bin     # embedding of golden final_message
    approved_at: 2025-06-10T12:00:00Z
    approved_by: "dana@…"
    config_fingerprint: { … }
```

A case is **promoted to golden** when:

- it was selected by the sampler, and
- it has passed 3 consecutive runs at ≥ 0.85 similarity, and
- a human approved it (`regression approve <case_id>`).

Golden refresh is an explicit, audited action — never automatic. `regression promote --case <id> --reason "intentional prompt change"` requires a linked change ticket.

---

## 5. Sandbox re-execution

Replay must not touch production systems.

- **Egress**: default-deny network namespace; only the model endpoint and an allow-listed mock registry resolve.
- **Tools**: every tool call is intercepted by the **tool shim**. Read-only tools (`analytics.query`, `search.*`) may hit a frozen fixture snapshot taken at capture time. Mutating tools (`jira.create_issue`, `billing.refund`, `email.send`) execute against **stubs** that return the recorded result and record the call — never a live side effect.
- **Determinism**: temperature pinned to the config default; `seed` fixed per case; clock frozen to the captured `ts` so relative-date prompts ("last quarter") resolve identically.
- **Isolation**: one container per case, 10-minute wall-clock timeout, 200k-token budget. Cases that time out or exceed budget are reported as `error`, not `pass`.
- **Concurrency**: 8 parallel workers by default (`--jobs 8`).

Cases whose captured `config_fingerprint.tool_schemas` no longer resolve against the current schema registry are flagged `schema-drift` and excluded from the