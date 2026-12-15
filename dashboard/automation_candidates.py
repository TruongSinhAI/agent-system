# Automation Candidates — Weekly Pattern Mining Job

## 1. Overview

Adds a scheduled weekly job that mines the last **30 days** of task execution history, clusters task signatures into recurring patterns, ranks those patterns by automation value (`frequency × average cost`), and emits an `automation_candidates` report.

The report lists the **top 5 patterns** with occurrence count, total tokens/cost, and current average latency, and generates a **draft automation recipe** (steps + tool calls) for the single most expensive pattern.

The report is exposed through the CLI as `agent report automation-candidates` and appended to `data/reports/automation_candidates.md`.

---

## 2. Inputs

| Source | Path / Table | Fields consumed |
|---|---|---|
| Task execution log | `data/tasks/executions.jsonl` | `task_id`, `signature`, `started_at`, `finished_at`, `tokens_in`, `tokens_out`, `cost_usd`, `tool_calls[]`, `status`, `params{}` |
| Signature index | `data/index/signatures.idx` | `signature` → `task_id[]` |
| Tool registry | `config/tools.yaml` | tool name, argument schema, idempotency flag |
| Cost table | `config/pricing.yaml` | model → `$/1k tokens` |

Only runs with `status ∈ {completed, completed_with_warnings}` are mined. Failed and cancelled runs are excluded from clustering but reported separately in the appendix.

---

## 3. Job Definition

### 3.1 Schedule

```yaml
# config/schedule.yaml
jobs:
  automation_candidates:
    schedule: "0 6 * * 1"        # Mondays 06:00 local
    timezone: local
    window_days: 30
    top_n: 5
    timeout_seconds: 900
    retry:
      attempts: 2
      backoff_seconds: [60, 300]
    lock: data/.locks/automation_candidates.lock
    outputs:
      - data/reports/automation_candidates.md
      - data/reports/automation_candidates.json
    idempotent: true
```

The job is also runnable on demand and never overwrites history — it **appends** a new dated section each run.

### 3.2 Invocation

```bash
agent job run automation-candidates
agent job run automation-candidates --window-days=30 --top-n=5 --dry-run
```

---

## 4. Pipeline

### 4.1 Signature extraction

Each execution is reduced to a normalized signature:

```
signature = normalize(tool_sequence) + normalize(param_shape)
```

- `normalize(tool_sequence)` — ordered tool names with argument keys stripped, e.g. `read_file → grep → edit_file`.
- `normalize(param_shape)` — parameter *types* and literal-vs-variable classification, so `edit_file(src/main.py, …)` and `edit_file(src/util.py, …)` collapse to one signature while `edit_file(a, b)` and `edit_file()` do not.
- Ngrams of length 3–6 are extracted from the tool sequence; runs longer than 6 steps are split into overlapping windows so long recipes are still matchable.

### 4.2 Clustering

```python
def cluster(executions, window_days=30):
    recent = [e for e in executions if e.started_at >= now() - timedelta(days=window_days)]

    exact = defaultdict(list)
    for e in recent:
        exact[e.signature].append(e)

    clusters = []
    for sig, members in exact.items():
        clusters.append(Cluster(signature=sig, members=members))

    # merge near-duplicates: same tool n-gram, Jaccard param-shape overlap >= 0.8
    merged = merge_similar(clusters, jaccard_threshold=0.8)

    # drop one-offs: a pattern must recur to be an automation candidate
    return [c for c in merged if len(c.members) >= 2]
```

Merge is transitive-closure based; merged clusters keep the most specific signature as their display label and record `merged_from[]` for traceability.

### 4.3 Ranking

```
score = occurrence_count × avg_cost_usd
```

where `avg_cost_usd` is the mean per-run cost across cluster members. Ties break on higher `occurrence_count`, then on more recent `last_seen_at`.

```python
def rank(clusters):
    for c in clusters:
        c.occurrence_count = len(c.members)
        c.total_tokens     = sum(m.tokens_in + m.tokens_out for m in c.members)
        c.total_cost_usd   = sum(m.cost_usd for m in c.members)
        c.avg_cost_usd     = c.total_cost_usd / c.occurrence_count
        c.avg_latency_s    = mean((m.finished_at - m.started_at).total_seconds() for m in c.members)
        c.p95_latency_s    = percentile95((m.finished_at - m.started_at).total_seconds() for m in c.members)
        c.score            = c.occurrence_count * c.avg_cost_usd
    return sorted(clusters, key=lambda c: (-c.score, -c.occurrence_count, c.last_seen_at))
```

The report body shows the **top 5** by this score. The recipe generator targets the **most expensive** pattern, defined as highest `total_cost_usd` among the top 5 (falling back to highest `avg_cost_usd` if totals tie).

---

## 5. Draft Automation Recipe Generation

For the most expensive pattern, a draft recipe is synthesized from the cluster's modal execution trace:

1. Take the median-length member trace as the canonical skeleton.
2. Align all member traces against it; steps present in ≥ 80% of members become fixed steps.
3. Parameters that varied across members become template placeholders (`{{repo_path}}`, `{{target_symbol}}`, …).
4. Parameters that were constant across all members are inlined as literals.
5. Steps present in < 80% of members are emitted as optional steps with the observed hit rate.
6. Each step is validated against `config/tools.yaml`; unknown tools are flagged `⚠ unverified` rather than dropped.
7. Steps whose tool is marked non-idempotent get a `guard:` precondition.

The recipe is emitted as **draft only** — it is written to the report and to `data/reports/automation_candidates.json` under `draft_recipes`, and is never auto-registered as an executable automation.

### 5.1 Recipe schema

```yaml
# data/recipes/draft/<pattern_id>.yaml
id: pattern_7f3a91
name: "Draft: refactor-and-test loop"
status: draft
generated_at: 2025-01-06T06:00:00Z
source_window_days: 30
coverage: 0.86          # fraction of cluster members this recipe reproduces
steps:
  - id: s1
    tool: read_file
    args: { path: "{{repo_path}}/src/{{target_module}}.py" }
  - id: s2
    tool: grep
    args: { pattern: "{{target_symbol}}", path: "{{repo_path}}" }
    depends_on: [s1]