Post-task knowledge-capture hook.

Runs automatically after every successful task completion and distills a knowledge entry that
records *what triggered the task, what worked, and what to watch out for* -- the task signature,
the tool sequence, the cost of the run, the outcome, and the reusable pattern it represents -- so
later tasks can start from a proven recipe instead of re-deriving one. No user action is
required: the hook is attached to the task executor's completion path and fires on every finish,
and the same path is reachable on demand through an internal command.

Today that signal is being thrown away. Roughly 438 tasks run per day and the knowledge base
holds 0 entries, so every run re-pays the cost of discovery. The pipeline below closes that gap.

Extraction
^^^^^^^^^^

On completion the hook runs a lightweight extractor over the finished task and pulls six fields out
of it -- ``trigger_pattern``, ``task_type``, ``winning_approach``, ``tools_used``,
``pitfalls_avoided``, ``verification_step`` -- and normalizes them into a single structured record.
Normalization lower-cases tool names, strips volatile arguments (timestamps, ids, absolute paths),
and de-duplicates ``tools_used`` while preserving first-seen order, because the order in which
tools were reached is part of the signal. ``trigger_pattern`` is the shortest stable phrase that
would have matched this task at intake; ``verification_step`` is the check that made the result
trustworthy, and is left empty rather than guessed at when the trace shows none was run. The
extractor is deliberately cheap -- it reads from the task's existing trace and never re-runs a tool
-- and it fails open: an extraction error is logged and the completion path proceeds untouched.

Capture hook: on_task_success(entry)
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

The capture hook is registered on the task executor's success callback and invoked as
``on_task_success(entry)`` once the task reports completion and before the executor returns to the
caller. It receives one structured entry and decides whether that run is worth keeping::

    {
      "task_signature":   [0.0213, -0.4471, 0.1180, "..."],
      "tools_used":

Reflection hook: capture(entry_type, task_id, payload)
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

A new module owns the write side of the knowledge base. It exposes a single function,
``capture(entry_type, task_id, payload)``, where ``entry_type`` is