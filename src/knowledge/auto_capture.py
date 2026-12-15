Post-task reflection hook.

Runs automatically after every completed task and distills a knowledge entry
that records *what was tried and what worked* -- the task intent, the tools and
steps used, the parameters that held up, wall-clock time, token cost, and a
one-line "what would make this faster next time" -- so later tasks can start
from a proven pattern instead of re-deriving one. No user action is required:
the hook is attached to the task executor's completion path and fires on every
finish.

Today that signal is being thrown away. Roughly 321 tasks run per day and the
knowledge base holds 0 entries, so every run re-pays the cost of discovery.
The hook below closes that gap.

Entry shape -- ``knowledge/entries/*.jsonl`` (one JSON object per line)::

    {
      "id":                "refl_01HZ8Y...",
      "timestamp":         "2024-05-01T12:00:00Z",
      "task_class":        "sql.generate",
      "pattern":           "<winning approach or prompt fragment>",
      "outcome":           "success" | "partial" | "failure",
      "evidence_task_id":  "task_9f2c1e",
      "confidence":        0.62,
      "tags":              ["sql", "join-rewrite", "cheap-model"],
      "intent":            "<normalized task intent>",
      "tools":             ["db.describe", "sql.generate", "sql.validate"],
      "steps":             [ ... ],
      "params":            { "<normalized inputs/params>": ... },
      "duration_s":        12.5,
      "token_cost":        { "prompt": 4820, "completion": 610 },
      "faster_next_time":  "<one line: what would make this faster next time>"
    }

The first eight fields are the stable schema; the rest are optional detail
carried when the executor has them. ``faster_next_time`` is always populated --
even on a failure it names the step that burned the time.

Trigger
^^^^^^^

Capture hangs off a single call in the