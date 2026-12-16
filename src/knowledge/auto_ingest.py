Candidate capture hook
----------------------
A ninth ingestion path captures *candidates* rather than confirmed knowledge.
It is registered on the task executor's completion path alongside the hooks
above, but it fires only when the finished task shows one of three signals
that a task was non-trivial or novel:

    (a) it required more than one attempt          (retry_count > 0)
    (b) it exceeded the p95 duration for its task type
    (c) it matched no existing KB entry *and* produced a reusable pattern

Any one signal is sufficient; the hook emits exactly one candidate per task
and never blocks the completion path:

    orchestrator.register_hook("on_task_complete", capture_candidate)

Each emission appends one JSON line to `data/kb_candidates.jsonl`:

    {
      "text":            "<distilled prose description of the pattern>",
      "tags":            ["<task_type>", "<pattern_used>", ...],
      "source_task_id":  "<uuid4 of the originating task>",
      "confidence":      float,   # 0.0 - 1.0, seeded by the trigger signal
      "seen":            1,
      "first_seen":      "<iso8601 utc>",
      "last_seen":       "<iso8601 utc>"
    }

`confidence` is seeded from the trigger: 0.35 for a single retry, 0.5 for a
p95 overrun, 0.6 for an unmatched-but-reusable pattern, and the maximum of the
applicable values when several signals fire together.

Bulk review
-----------
`kb review --pending` loads every line of `data/kb_candidates.jsonl`, groups
candidates by normalized `text` hash, and presents them for bulk promote or
discard:

    kb review --pending                 # interactive bulk promote/discard
    kb review --pending --promote all   # promote every pending candidate
    kb review --pending --discard all   # discard every pending candidate

Promotion moves a candidate into `knowledge/entries.jsonl` (and the SQLite
index) with `status = "promoted"`; discarding drops the line from the pending
file and records it in `data/kb_discards.jsonl` so the same text is not
re-proposed.

Auto-promotion
--------------
Because the same pattern is frequently re-observed before a human reviews it,
candidates are deduplicated on write by their normalized `text` hash. A repeat
observation of an already-pending candidate does not append a new line; it
bumps `seen`, refreshes `last_seen`, and re-seeds `confidence` upward. Once a
candidate is seen 3+ times it is auto-promoted, preventing duplicate storage
of the same pattern:

    if candidate["seen"] >= 3:
        promote(candidate)          # status = "promoted", seen preserved
    else:
        upsert_pending(candidate)   # seen += 1, confidence = max(old, new)

Auto-promoted entries carry `provenance_json = {"auto_promoted": true,
"seen": <n>}` so they can be demoted later if they prove unreliable.

Automatic distillation
----------------------
A distillation pipeline runs after every N completed tasks (N = 25 by default,
set by `KB_DISTILL_EVERY`) and, failing that trigger, nightly via cron at
03:15 local time (`kb distill --nightly`). It reads the tasks completed since
the last run, distils each into a structured row, and writes those rows into
the knowledge base, which starts empty. Each entry has the schema:

    {
      "id":             "<uuid4>",
      "task_signature": "<normalized prompt + tool sequence>",
      "strategy_used":  "<strategy identifier>",
      "duration_ms":    int,
      "token_cost":     int,
      "outcome":        "success" | "failure" | "partial",
      "timestamp":      "<iso8601 utc>",
      "tags":           ["<task_type>", ...],
      "seen_count":     1
    }

Rows are deduplicated by the hash of `task_signature`; a repeat observation
does not append a near-identical row but increments `seen_count` on the
existing entry and refreshes its `timestamp`:

    key = sha256(normalize(task_signature))
    if key in index:
        index[key]["seen_count"] += 1
        index[key]["timestamp"] = now()
    else:
        index[key] = new_entry()   # seen_count = 1

The first run seeds the base from today's 1083 successful runs, so the
knowledge base is never empty at query time: those runs are distilled in
chronological order and written as the initial 20 entries (the 20 most
frequently repeated task signatures, each carrying its true `seen_count`).
Later runs append only genuinely new signatures.

Post-task ingestion pipeline
----------------------------
A tenth path ingests knowledge automatically after *every* completed task,
without waiting for a trigger signal or a distillation window. It is
registered on the same completion path as `capture_candidate` but is
unconditional:

    orchestrator.register_hook("on_task_complete", ingest_task_record)

For each finished task it extracts six fields — `task_intent`, `tool_calls`,
`parameters`, `duration`, `output_hash`, `retry_count` — normalizes them, and
writes one structured record to `knowledge/entries.jsonl`:

    {
      "id":              "<uuid4>",
      "ts":              "<iso8601 utc>",
      "task_type":       "<task_type>",
      "intent_embedding": [<float>, ...],   # fixed-dim embedding of task_intent
      "tool_sequence":   ["<tool>", "<tool>", ...],
      "params_template": "<parameters with values masked as {name}>",
      "outcome":         "success" | "failure" | "partial",
      "latency_ms":      int,
      "tokens":          int,
      "tags":            ["<tag>", ...]
    }

Writes are gated by a novelty check: the record's `intent_embedding` is
compared against the embeddings of existing entries, and it is stored only if
the maximum cosine similarity is below 0.85. Entries at

Post-task reflection hook
-------------------------
An eleventh path reflects on the finished task itself rather than on its raw
trace. It runs after every successful task and writes one structured KB entry
describing what was done, not merely what happened:

    orchestrator.register_hook("on_task_reflect", reflect_on_task)

The entry schema is:

    {
      "task_signature":   "<sha256 of normalized prompt + tool sequence>",
      "task_type":        "<task_type>",
      "tools_used":       ["<tool>", "<tool>", ...],
      "params":           "<parameters with values masked as {name}>",
      "duration_ms":      int,
      "token_cost":       int,
      "outcome":          "success" | "failure" | "partial",
      "reusable_pattern": "<distilled description of the reusable pattern>",
      "seen_count":       1,
      "confidence":       "low" | "medium" | "high"
    }

`task_signature` is the deduplication key. A repeat observation of a
signature does not append a near-identical entry; it increments `seen_count`
on the existing entry instead:

    key = sha256(normalize(prompt) + normalize(tool_sequence))
    if key in index:
        index[key]["seen_count"] += 1
        if index[key]["seen_count"] >= 3:
            index[key]["confidence"] = "high"
    else:
        index[key] = new_entry()   # seen_count = 1, confidence = "low"

Entries are promoted to `confidence: high` at `seen_count >= 3`, which is the
threshold at which a pattern is treated as established rather than
occasional; below that they remain `low` or `medium` as `seen_count` grows.

The hook is wired into the task executor's `finally` block, so it fires on
both the success and the failure path and cannot be skipped by an early
return or a raised exception:

    try:
        result = run(task)
    finally:
        reflect_on_task(task,

Post-task success ingestion
---------------------------
A twelfth path ingests only *successful* work, in compact form, so the KB
accumulates a cheap record of what actually worked. It runs after every task
whose status is `success` and skips every other outcome:

    orchestrator.register_hook("on

Post-task auto