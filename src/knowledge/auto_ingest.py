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
      "summary":         "<one-paragraph dist