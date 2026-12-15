"""Automatic knowledge distillation for the agent execution loop.

Problem
-------
The knowledge base (KB) shipped with 0 entries even though the system runs
~363 tasks/day: completed tasks and the knowledge they produced were
discarded, so no learning loop existed.

This module adds a post-task distillation pipeline, :func:`distill`, that runs
after every completed task and writes a knowledge entry to the KB. It is
triggered from the task-completion hook in ``src/core/task_runner.py``::

    # src/core/task_runner.py  (task-completion hook)
    from src.knowledge.distill import distill

    async def _on_task_complete(self, record: TaskRecord) -> None:
        ...
        if record.status == "success":
            await distill(record)

Pipeline
--------
1. Normalize the request and embed it into ``intent_signature``.
2. Capture the winning ``solution_trace``, ``tool_calls_used`` and
   ``artifacts_produced``.
3. Compare the candidate signature against existing entries by cosine
   similarity.
4. Similarity > ``SIMILARITY_THRESHOLD`` (0.92) -> the candidate is a
   duplicate: increment ``hit_count`` and refresh ``last_used_at`` instead of
   inserting a new row.
5. Otherwise insert a fresh entry.

Entry schema
------------
::

    {
      "id":                 "kb_<sha1>",
      "task_id":            "task_...",
      "task_type":          "browser_research",
      "intent_signature":   [0.12, -0.34, ...],   # embedding of normalized request
      "solution_trace":     [{"step": 1, "action": "...", "tool": "..."}],
      "tool_calls_used":    ["search", "click", "extract"],
      "artifacts_produced": ["output/report.md"],
      "duration_ms":        18234,
      "tokens":             4096,
      "created_at":         "2024-01-01T00:00:00+00:00",
      "hit_count":          1,
      "last_used_at":       "2024-01-01T00:0