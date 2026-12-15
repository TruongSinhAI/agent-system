#!/usr/bin/env python3
"""
Automatic knowledge-base writer.

Runs at the end of every successful task, extracts a reusable record from the
task result, and upserts it into `knowledge/entries.jsonl`.

Recorded per observation
------------------------
    task_type               e.g. "refactor_module"
    input_signature_hash    sha256[:16] of the *normalized* task input
    steps                   tool/step sequence, in order
    latency_ms              last / mean / p50 / samples
    token_cost              last / total / mean
    output_shape            structural description of the final output
    confidence              increments on every repeat observation

Dedupe rules
------------
    * composite key  = task_type + "::" + input_signature_hash
    * a repeat observation with the same signature hash updates the existing
      entry (confidence += 1) instead of appending a new line
    * the same hash seen under a *different* task_type is folded into the
      existing entry and recorded under `alias_task_types`

Success trace distiller
-----------------------
A second, independent ingestion path runs after each *successful* task
completion. It hashes the normalized task signature
(`intent` + tool sequence + params) and, when the task succeeded, writes a
trace record to SQLite at `data/kb.sqlite3`:

    {
      "task_signature":   "<intent>|<tool.tool|...>|<params>",
      "resolved_plan":    [...],
      "tools_used":       [...],
      "total_latency_ms": int,
      "token_cost":       int,
      "retry_count":      int,
      "output_schema":    {...},
      "timestamp":        "<iso8601 utc>"
    }

The record is stored in the `traces` table with the columns

    id, signature_hash, plan_json, embedding, hit_count, last_used, created_at

`signature_hash` is the sha256[:16] of the canonicalized signature; the full
record above is serialized into `plan_json`. Repeat observations of the same
signature bump `hit_count` / `last_used` instead of inserting a new row.

The distiller is installed as a *post-hook* in the task orchestrator's

Post-task distillation pipeline
-------------------------------
A third ingestion path runs after *every* task completion, successful or not.
It is registered on the task lifecycle hook `on_task_complete`:

    orchestrator.register_hook("on_task_complete", distill_after_task)

The hook invokes a deliberately cheap summarizer (a single small-model pass,
no replanning, no extra tool calls) that extracts five things from the
finished task:

    task_type            coarse classification of the work performed
    pattern_used         the strategy/recipe the agent converged on
    tool_sequence        ordered list of tools invoked
    gotchas              pitfalls hit, and how each was resolved
    verification_result  pass/fail plus the evidence used to verify

Those fields are folded into one structured knowledge-base entry:

    {
      "id":              "<uuid4>",
      "task_type":       "<task_type>",
      "summary":         "<one-paragraph distillation of what was done>",
      "pattern_used":    "<recipe name>",
      "tool_sequence":   ["tool.tool", ...],
      "gotchas":         [{"gotcha": "...", "resolution": "..."}],
      "verification":    {"result": "pass", "evidence": ["..."]},
      "timestamp":       "<iso8601 utc>"
    }

Episodic memory hook
--------------------
A fourth ingestion path writes an *episodic* entry for every completed task,
successful or failed. It is triggered from the task completion handler in
`src/core/executor.py` via the `on_task_complete(task, result)` callback:

    orchestrator.register_hook("on_task_complete", on_task_complete)

    def on_task_complete(task, result) -> None:
        ...

Each invocation appends one episode to `knowledge/episodes.jsonl` and mirrors
it into the `episodes` table of `data/kb.sqlite3`:

    {
      "task_id":           "<uuid4>",
      "timestamp":         "<iso8601 utc>",
      "normalized_intent": {
        "embedding":       [<float>, ...],   # small-model, L2-normalized
        "keywords":        ["...", "..."]    # lowercased, stop-word filtered
      },
      "plan":              [step, ...],      # resolved plan, in order
      "tool_sequence":     ["tool.tool", ...],
      "output_hash":       "sha256[:16] of the final output",
      "duration_ms":       int,
      "token_cost":        int,
      "retry_count":       int,
      "confidence":        float             # self-reported, 0.0 - 1.0
    }

Retention window
----------------
    * `EPISODIC_RETENTION_DAYS` (default: 90) bounds how long episodes are kept
    * every hook invocation runs a compaction pass that drops episodes whose
      `timestamp` falls outside the window
    * set the value to 0 to retain episodes indefinitely

Episodic dedupe

Post-task knowledge hook
------------------------
A fifth ingestion path writes exactly one knowledge entry per completed task,
successful or failed. It is wired at the very end of the task executor, after
verification and result packaging, so ingestion is automatic and requires no
manual curation:

    orchestrator.register_hook("on_task_complete", write_knowledge_entry)

Each invocation appends a single JSON line to `knowledge/entries.jsonl` and
mirrors it into a SQLite index at `knowledge/index.db` used for retrieval:

    {
      "task_type":        "<task_type>",
      "input_signature":  {
        "prompt_hash":    "sha256[:16] of the normalized prompt",
        "tool_args_hash": "sha256[:16] of the normalized tool args"
      },
      "plan":             [step, ...],       # resolved plan/steps, in order
      "tool_sequence":    ["tool.tool", ...],
      "duration_ms":      int,
      "token_cost":       int,
      "output_hash":      "sha256[:16] of the final verified output",
      "timestamp":        "<iso8601 utc>"
    }

The index is created lazily on first write and holds one row per JSONL entry:

    CREATE TABLE entries (
      id                    TEXT PRIMARY KEY,   -- uuid4
      task_type             TEXT,
      input_signature_hash  TEXT,               -- task_type::prompt_hash::args_hash
      output_hash           TEXT,
      created_at            TEXT,
      embedding             BLOB,               -- float32[n], L2-normalized
      confidence            REAL,
      status                TEXT,               -- candidate|promoted|quarantined
      provenance_json       TEXT
    );

    CREATE INDEX entries_status_conf ON entries (status, confidence DESC);

Trajectory distillation CLI
---------------------------
A sixth ingestion path turns *trajectories* -- the recorded traces written by
the success trace distiller -- into curated knowledge entries. Unlike the
hooks above, which fire one entry per task, this path is deliberately batch
oriented and is driven by an explicit CLI so a human stays

Success distillation pipeline
-----------------------------
A seventh ingestion path runs *nightly* (cron: `0 3 * * *`) over the task
ledger and backfills the knowledge base, which is otherwise empty until the
first hook fires. It is batch oriented, reads only completed tasks, and never
blocks a live task:

    # nightly, over every task closed in the last ledger window
    kb-distill nightly --ledger data/ledger.jsonl --out data/kb/entries.jsonl

For each completed task the pipeline extracts exactly six things:

    task_type            coarse classification of the work performed
    tool_sequence        ordered tool/API sequence actually invoked
    input_schema_shape   structural shape of the task input (keys, types,
                         nesting depth; values replaced by type markers)
    latency_ms           wall-clock duration of the task
    token_cost           tokens billed for the task
    output_template      the final output with concrete values masked into
                         placeholders, so the shape is reusable

Deduplication and exemplar selection
------------------------------------
Entries are keyed by a `task_type` hash -- sha256[:16]

Success ingestion hook
----------------------
An eighth ingestion path, `ingest_success(task_result)`, is registered on the
task executor's completion path and fires only when `task_result.status ==
"success"`. It appends