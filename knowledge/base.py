"""Auto-ingest pipeline for the knowledge base.

Runs as a post-hook at the end of every successful task and appends a compact
"prior solution" record to a JSONL knowledge store:

    knowledge/entries.jsonl

Record schema (one JSON object per line):

    {
        "task_id":        "2025-06-02T09:14:51Z#8f3c1a2b",
        "prompt_summary": "refactor the exporter so ...",
        "plan_steps":     ["inspect schema", "patch writer", "run tests"],
        "tool_calls":     ["read_file", "shell"],
        "duration_ms":    48213,
        "tokens_used":    18342,
        "output_hash":    "sha1:1f4e2d...",
        "tags":           ["python", "refactor", "exporter"],
        "created_at":     "2025-06-02T09:15:39Z"
    }

An in-memory inverted index over tags and tool names is rebuilt on load so that
retrieval never touches disk.  `KnowledgeBase.query(text, k=5)` scores entries
with TF-IDF over tags + prompt summary (+ plan steps and tool names at lower
weight) and the top-k results are injected into the planner prompt as a
`## Prior successful approaches` block via `planner_block()` /
`augment_planner_prompt()`.

Public API
----------
    kb = KnowledgeBase()                            # or KnowledgeStore()
    kb.record(task_id, prompt_summary, plan_steps,
              tool_calls, duration_ms, tokens_used,
              output_hash, tags)                    -> KnowledgeEntry
    kb.query(text, k=5)                             -> List[SearchHit]
    kb.planner_block(text, k=5)                     -> "## Prior successful approaches\\n..."
    kb.bootstrap(limit=477)                         -> back-fill from today's task logs

    install(kb, runner)          # wires the post-hook into a task runner

Wiring is duck-typed: `install()` will use `runner.register_post_hook`,
`runner.add_post_hook`, `runner.post_hooks.append