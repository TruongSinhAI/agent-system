# Replay-Based Regression Harness

Status: proposed → implementable
Scope: `harness` CLI (`snapshot`, `run`), `regression` subcommand, episode capture, golden store, sandbox re-execution, semantic diff, CI/deploy gate.

---

## 1. Purpose

Any change to a prompt, a model version, or a tool schema can silently degrade agent behaviour. Unit tests assert structure; they do not assert *behaviour*. This harness closes that gap by re-executing a representative sample of **real captured tasks** against the current configuration and comparing results to stored golden outputs.

```
harness run --sample 25 --window 7d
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

Selection algorithm (`harness/internal/sample.go`):

1. Filter episodes to `ts >= now - 7d` and `outcome.status != error` and redaction-clean.
2. Bucket by stratum key.
3. **Proportional allocation** per bucket, with a **floor of 1** for any bucket with ≥ 5 eligible episodes (so rare tool signatures are never dropped).
4. Fill to exactly 25 by largest-remainder allocation; overflow buckets are ranked by `tokens.in` descending (heavier tasks are more regression-sensitive).
5. Deduplicate near-identical inputs: embeddings are computed at capture time; any candidate with cosine > 0.97 to an already-selected episode is skipped and replaced by the next-ranked candidate.

`--window` accepts `7d`, `24h`, `30d`, or an absolute range `--from 2025-06-01 --to 2025-06-08`. `--sample` accepts any integer; the deploy gate is defined in terms of *fraction*, so non-25 sample sizes still gate correctly (see §7).

---

## 4. Golden output store

Golden outputs live in `tests/cases/`, keyed by a stable case ID.

```
tests/cases/
  ep_01J9ZK4T7Q.json    # frozen task: inputs + expected output shape
  ep_01J9ZK5B2M.json
  …
```

A case file holds the frozen inputs, the expected output shape, the stratum metadata, and the embedding of the golden `final_message`:

```json
{
  "task_id": "ep_01J9ZK4T7Q",
  "source_episode": "ep_01J9ZK4T7Q",
  "captured_at": "2025-06-14T09:31:22Z",
  "input": { "message": "…", "attachments": [], "context": { "workspace": "ws_4412" } },
  "stratum": { "intent": "analysis", "tool_signature": ["analytics.query","jira.create_issue"], "complexity": "2" },
  "expected": {
    "final_message": "Churn rose 4.2% in Q1, driven primarily by…",
    "tool_calls": [ { "tool": "jira.create_issue", "args_schema": "jira.create_issue.v3" } ],
    "artifacts": []
  },
  "embedding": "sha256:…",
  "config_fingerprint": { "prompts": "sha256:8f2c…", "model": "claude-sonnet-4-20250514", "tool_schemas": "sha256:1