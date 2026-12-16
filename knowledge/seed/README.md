```
knowledge/SCHEMA.md
```

# Knowledge Base Schema

Every entry in this knowledge base — whether hand-authored in `seed/` or captured
automatically after a run — MUST be machine-readable and carry the same field set.

## Entry shape

```yaml
id: kb-<kind-prefix>-<4+ digit sequence>   # stable, unique, never reused
kind: task | decision | glossary | failure | note
source_task_ids: ["run-2024-001", "run-2024-014"]  # runs/observations that motivated it; [] if seeded
created_at: 2024-01-01T00:00:00Z            # ISO 8601, UTC
confidence: 0.0                             # 0.0–1.0; seeded = 1.0, auto-captured starts at 0.5
tags: []                                    # lowercase, hyphenated, controlled vocabulary below
body: |
  Free-form markdown. One entry = one idea.
```

## Required rules

- `id` prefix by kind: `kb-task-`, `kb-dec-`, `kb-glo-`, `kb-fai-`, `kb-note-`.
- `source_task_ids` is always present; empty list is allowed, missing key is not.
- `confidence` rises when an entry is reused and confirmed, decays 0.05 per
  contradiction; entries below `0.2` are moved to `archive/`, never deleted.
- `body` must be self-contained — no references to "above", "the previous run".
- Append-only for `kind: decision`. Corrections are new entries that cite the
  superseded `id` in `tags` as `supersedes:kb-dec-0007`.

## Controlled tag vocabulary

`routing`, `retry`, `config`, `schema`, `parsing`, `timeout`, `auth`,
`rate-limit`, `cost`, `idempotency`, `prompt`, `tooling`, `dedup`, `manual`

## File map

| Path | Purpose |
|---|---|
| `knowledge/SCHEMA.md` | This file — entry contract |
| `knowledge/seed/tasks.yaml` | Recurring task types, input shape, tool sequence, duration |
| `knowledge/seed/decisions.md` | Append-only routing/retry/config log with rationale |
| `knowledge/seed/glossary.md` | Domain terms and entity aliases seen in prompts |
| `knowledge/seed/failure_patterns.md` | Recurring failure modes (placeholder-initialized) |
| `knowledge/archive/` | Entries dropped below confidence floor |

---

```
knowledge/seed/tasks.yaml
```

# Recurring task types observed across the 36 daily runs.
# One entry per task TYPE, not per run. Durations are medians of observed runs.

- id: kb-task-0001
  kind: task
  source_task_ids: ["run-2024-001", "run-2024-004", "run-2024-009", "run-2024-021"]
  created_at: 2024-01-01T00:00:00Z
  confidence: 1.0
  tags: [routing, tooling, idempotency]
  body: |
    name: inbox-triage
    frequency: daily, 07:00
    observed_runs: 36
    input_shape:
      messages: list[{from, subject, body_preview<=400, received_at}]
      max_batch: 50
    tool_sequence:
      - fetch_inbox(since=last_run)
      - classify(message) -> {bucket, urgency}
      - route(bucket) -> {folder, notify?}
      - summarize(bucket=urgent)
    duration_median_s: 42
    duration_p95_s: 118
    notes: Idempotent on message_id; re-running with same window is safe.

- id: kb-task-0002
  kind: task
  source_task_ids: ["run-2024-002", "run-2024-011", "run-2024-018", "run-2024-030"]
  created_at: 2024-01-01T00:00:00Z
  confidence: 1.0
  tags: [parsing, tooling, cost]
  body: |
    name: report-extract
    frequency: daily, 09:30
    observed_runs: 29
    input_shape:
      documents: list[{path, mime, size_kb}]
      mime_allowed: [text/csv, application/pdf, text/markdown]
    tool_sequence:
      - ingest(document)
      - extract_tables(document)
      - normalize(schema=canonical_metrics_v2)
      - append_to(ledger=metrics_daily)
    duration_median_s: 260
    duration_p95_s: 910
    notes: PDF branch is 4x slower than CSV; split the batch when >8 PDFs.

- id: kb-task-0003
  kind: task
  source_task_ids: ["run-2024-003", "run-2024-013", "run-2024-025"]
  created_at: 2024-01-01T00:00:00Z
  confidence: 1.0
  tags: [retry, rate-limit, tooling]
  body: |
    name: api-sync
    frequency: daily, 12:00 and 18:00
    observed_runs: 72 (2/day)
    input_shape:
      endpoints: list[{name, since_cursor}]
      page_size: 100
    tool_sequence:
      - open_cursor(endpoint)
      - page(endpoint, cursor) loop until has_more=false
      - upsert(records)
      - commit_cursor(endpoint)
    duration_median_s: 155
    duration_p95_s: 640
    notes: Cursor committed only after successful upsert; never before.

- id: kb-task-0004
  kind: task
  source_task_ids: ["run-2024-005", "run-2024-016", "run-2024-028", "run-2024-036"]
  created_at: 2024-01-01T00:00:00Z
  confidence: 1.0
  tags: [config, prompt, dedup]
  body: |
    name: digest-compose
    frequency: daily, 20:00
    observed_runs: 36
    input_shape:
      sections: list[{title, items<=12, source_task_ids}]
      tone: neutral
      max_words: 600
    tool_sequence:
      - collect(section_sources)
      - dedupe(items, key=title+date)
      - compose(sections)
      - deliver(channel=daily-digest)
    duration_median_s: 88
    duration_p95_s: 205
    notes: Dedupe must run before compose; post-compose dedupe loses provenance.

- id: kb-task-0005
  kind: task
  source_task_ids: ["run-2024-006", "run-2024-022"]
  created_at: 2024-01-01T00:00:00Z
  confidence: 0.8
  tags: [manual, tooling]
  body: |
    name: ledger-reconcile
    frequency: weekly, Friday 17:00
    observed_runs: 5
    input_shape:
      ledger: metrics_daily
      window: last_7d
    tool_sequence:
      - diff(ledger, source_of_truth)
      - report(drift)
    duration_median_s: 340
    duration_p95_s: 700
    notes: Low confidence — only 5 observations; promote to 1.0 after 10 runs.

---

```
knowledge/seed/decisions.md
```

# Decisions — append-only

Routing, retry, and configuration decisions with