Post-task auto
--------------
A thirteenth path writes to the knowledge base automatically after *every*
completed task, successful or not, in a compact per-task-type form. It is
registered on the same completion path as `capture_candidate` and
`ingest_task_record`:

    orchestrator.register_hook("on_task_complete", write_kb_entry)

For each finished task it extracts six fields — `task_type`,
`input_signature`, `winning_approach`, `tool_sequence`, `duration`,
`token_cost` — and upserts one KB entry keyed by a normalized hash of the
task type:

    {
      "kb_key":            "<sha256 of normalized task_type>",
      "task_type":         "<task_type>",
      "input_signature":   "<normalized prompt + parameters>",
      "winning_approach":  "<strategy identifier that succeeded>",
      "tool_sequence":     ["<tool>", "<tool>", ...],
      "duration":          int,
      "token_cost":        int,
      "confidence":        float,   # 0.0 - 1.0
      "use_count":         int,
      "last_outcome":      "success" | "failure" | "partial"
    }

The upsert is keyed on `kb_key`, so a second task of the same type never
appends a second entry; it updates the existing one. When a later task with a
matching `input_signature` succeeds using the same `winning_approach`, the
entry's `confidence` is bumped and `use_count` is incremented:

    if entry["input_signature"] == task.input_signature and \
       entry["winning_approach"] == task.winning_approach and \
       task.status == "success":
        entry["use_count"]  += 1
        entry["confidence"]  = min(1.0, entry["confidence"] + 0.1)
    elif task.status != "success":
        entry["confidence"]  = max(0.0, entry["confidence"] - 0.1)

Any failure decays `confidence` by the same step regardless of signature or
approach, so a pattern that keeps failing is demoted rather than deleted.

The store is seeded today with the 467 successful task traces from the last
7 days, so the KB is not empty going forward: those traces are distilled in
chronological order and written as the initial set of entries, each carrying
its true `use_count` and a `confidence` seeded from its outcome. Later runs
upsert against those keys instead of appending duplicates.