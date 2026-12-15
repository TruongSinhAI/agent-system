"""Auto-ingest pipeline for the knowledge base.

Runs as a post-hook at the end of every successful task.  The hook performs
*auto-extraction*: it parses the task's tool-call trace, final output and
parameters into one or more candidate knowledge records

    {
        "trigger_signature": "refactor exporter writer schema",
        "pattern":           "read_file -> edit_file -> shell(pytest) -> verify",
        "outcome":           "success: tests_green: exporter emits csv",
        "confidence":        0.91,
        "source_task_id":    "2025-06-02T09:14:51Z#8f3c1a2b",
        "tool_calls":        ["read_file", "edit_file", "shell"],
        "tags":              ["python", "refactor", "exporter"],
        "hit_count":         1
    }

Routing rule
------------
    confidence >= 0.8  ->  appended to knowledge/entries.jsonl  (promoted)
    confidence <  0.8  ->  queued in knowledge/pending/*.json   (human review)

Deduplication
-------------
Every candidate carries a normalized `trigger_signature`.  The signature is
canonicalised (lower-cased, absolute paths collapsed, UUID/hash/timestamp/number
tokens replaced by placeholders, punctuation folded, whitespace collapsed) and
then hashed with SHA-1.  The hash is the deduplication key: a repeated identical
workflow does **not** create a second record, it increments `hit_count` on the
existing entry and refreshes its recency/confidence instead.

Records also keep an in-memory inverted index over tags and tool names so that
retrieval never touches disk.  `KnowledgeBase.query(text, k=5)` scores entries
with TF-IDF over trigger_signature + pattern + tags (+ outcome at lower weight)
and the top-k results are injected into the planner prompt as a
`## Prior successful approaches` block via `planner_block()` /
`augment_planner_prompt()`.

Public API
----------
    kb = KnowledgeBase()                            # or KnowledgeStore()
    kb.ingest(task_result)                          -> List[IngestDecision]
    kb.record(task_id, prompt_summary, plan_steps,
              tool_calls, duration_ms, tokens_used