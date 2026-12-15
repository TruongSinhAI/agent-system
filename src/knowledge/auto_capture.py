Post-task knowledge-capture hook.

Runs automatically after every successful task completion and distills a knowledge entry that
records *what was tried and what worked* -- the task signature, the hash of the inputs, the
strategy that was chosen, wall-clock duration, the tool calls made, and an output validation
score -- so later tasks can start from a proven recipe instead of re-deriving one. No user action
is required: the hook is attached to the task executor's completion path and fires on every
finish, and the same path is reachable on demand through an internal command.

Today that signal is being thrown away. Roughly 321 tasks run per day and the knowledge base
holds 0 entries, so every run re-pays the cost of discovery. The pipeline below closes that gap.

Extraction
^^^^^^^^^^

On completion the hook pulls six fields out of the finished task -- ``task_signature``,
``inputs_hash``, ``chosen_strategy``, ``duration_ms``, ``tool_calls``,
``output_validation_score`` -- and normalizes them into a single structured record. Normalization
lower-cases tool names, strips volatile arguments (timestamps, ids, absolute paths), and hashes
the input payload with sha256 so that equivalent inputs collapse to the same ``inputs_hash``.
Tool order is part of the signal and is never sorted.

Entry shape -- ``data/knowledge/episodes.jsonl`` (one JSON object per line)::

    {
      "id":                      "kb_01HZ8Y...",
      "task_signature":          "sql.generate",
      "inputs_hash":             "9f2c1e7b...",
      "chosen_strategy":         "schema-first",
      "duration_ms":             12500,
      "tool_calls":              ["schema.describe", "sql.generate", "sql.validate"],
      "output_validation_score": 0.92,
      "retries":                 1,
      "near_miss":               false,
      "success_count":           1,
      "last_used":               "2024-05-01T12:00:00Z"
    }

``task_signature`` names the task family, ``inputs_hash`` is the stable digest of the input
payload, ``chosen_strategy