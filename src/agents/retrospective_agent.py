## 10. Daily RetrospectiveAgent (02:00)

A lightweight companion to the weekly retrospective. It runs every night at 02:00, reads
`metrics/daily.jsonl` plus the trailing 24h of task logs, and writes a same-day report to
`reports/retro-YYYY-MM-DD.md`. It never mutates task records, never mutates `config/rules/` outside
the `proposed/` directory, and never auto-applies a rule.

### 10.1 Agent definition

```yaml
# agents/retro-daily.yaml
name: RetrospectiveAgent
kind: analysis
schedule:
  type: cron
  expr: "0 2 * * *"           # 02:00 daily
  timezone: local
  catch_up: skip
  lock: reports/.retro-daily.lock
window:
  hours: 24                   # [yesterday 02:00, today 02:00)
  compare_against: previous   # prior 24h window, same anchor
inputs:
  daily_metrics: metrics/daily.jsonl   # one JSON object per day
  tasks: task_store                    # last 24h of task logs
outputs:
  report: "reports/retro-{iso_date}.md"
  proposed_rules: config/rules/proposed/   # one file per proposal, status: pending
  decision_log: reports/retro-decisions
```

---

## 11. Nightly Retrospective Agent (post-batch)

A third variant that is **event-triggered rather than clock-triggered**: it runs once the daily task
batch completes, so it always sees a complete day of traces rather than a truncated window. Where
the weekly agent (§2) and the daily agent (§10) produce reports for humans, this agent produces
**machine-readable knowledge entries** that the planner can retrieve at task time.

It reads the day's task trace log — one record per task carrying `task_id`, `prompt`, the ordered
list of tool calls, `step_count`, `latency_ms`, `token_cost`, and the final output — clusters tasks
by **intent signature**, and for every cluster with **>= 3 occurrences** emits a structured
knowledge entry describing the approach that actually worked.

### 11.1 Agent definition

```yaml
# agents/retro-nightly.yaml
name: RetrospectiveAgent
kind: analysis
trigger:
  type: on_batch_complete        # fires when the daily task batch reports done
  batch: daily_task_batch
  catch_up: skip                 # a missed batch does not retro-fire
  lock: knowledge/.retro-nightly.lock
window:
  scope: current_batch           # exactly the traces the batch produced
inputs:
  trace_log: logs/tasks/{date}.jsonl
    fields: [task_id, prompt, tool_calls, step_count, latency_ms, token_cost, final_output]
  existing_entries: knowledge/entries/   # for dedupe by pattern_signature
clustering:
  key: intent_signature
  intent_signature: "sha1(normalize(prompt_embedding) + tool_sequence_hash)"
  prompt_embedding: embedding(normalize(prompt))   # lowercased, whitespace-folded, args stripped
  tool_sequence_hash: "sha1(concat(tool_name for tool in tool_calls))"
  min_cluster_size: 3
dedupe:
  by: pattern_signature
  similarity: cosine
  threshold: 0.85
  on_match: increment_occurrence_count
outputs:
  entries: knowledge/entries/*.json
  run_log: logs/retro-nightly.jsonl
limits:
  min_cluster_size: 3
  max_entries_per_run: 20
```

### 11.2 Clustering

Each trace's `prompt` is normalized (lowercased, whitespace-folded, argument literals stripped) and
embedded; the embedding is concatenated with a hash of the ordered tool-call sequence and hashed to
produce the **intent signature**. Two tasks land in the same cluster when their prompts are
semantically equivalent *and* they exercised the same tool sequence — clusters are therefore
"same intent, same route", not merely "same topic".

Clusters with fewer than 3 occurrences are dropped: a two-occurrence pattern is not yet evidence of
a repeatable approach. The dropped count is recorded in the run log.

### 11.3 Emitted knowledge entry

For every surviving cluster the agent emits:

```json
{
  "pattern": "summarize a PDF into a bulleted brief",
  "winning_approach": "extract text once, chunk at 8k, map-reduce with a single final pass",
  "tool_sequence": ["pdf.extract", "text.chunk", "llm.map", "llm.reduce"],
  "avg_steps": 4.2,
  "avg_latency_ms": 9180,
  "avg_tokens": 6340,
  "pitfalls": [
    "re-extracting the PDF per chunk doubles latency",
    "map pass without a reduce pass truncates the brief"
  ]
}
```

Written to `knowledge/entries/*.json` under the persisted schema:

```json
{
  "id": "ent_01HZ...",
  "pattern_signature": "sha1:9f2c...",
  "category": "pdf_summarization",
  "approach": "extract text once, chunk at 8k, map-reduce with a single final pass",
  "tool_sequence": ["pdf.extract", "text.chunk", "llm.map", "llm.reduce"],
  "metrics": {
    "avg_steps": 4.2,
    "avg_latency_ms": 9180,
    "avg_tokens": 6340,
    "occurrence_count": 11
  },
  "confidence": 0.78,
  "created_from_task_ids": ["t_8812", "t_8840", "t_8903", "t_8977"],
  "last_validated": "2025-02-17"
}
```

`confidence` is derived from cluster size, rubric-score mean over the cluster's tasks, and the
spread of `latency_ms`; it is never asserted as a fixed constant.

### 11.4 Deduplication

Before writing, each candidate signature is compared against existing entries in
`knowledge/entries/` by **cosine similarity over the prompt embedding**, with a threshold of
`0.85`. Above the threshold the agent does **not** create a new file: it increments
`occurrence_count`, refreshes the averaged `metrics`, appends any new `task_id` to
`created_from_task_ids`, and updates `last_validated`. Below the threshold the candidate is written
as a new entry.

### 11.5 CLI

```bash
retro run                     # process the most recent completed batch
retro run --date 2025-02-17   # process a specific day's trace log
retro run --dry-run           # cluster and print entries; write nothing
```

`--dry-run` performs clustering, dedupe matching, and entry construction, then prints the entries
that would be written without touching `knowledge/entries/` or the run log.

Like the weekly and daily variants, this agent never mut