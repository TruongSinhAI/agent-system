Post-task knowledge-capture hook.

Runs automatically after every successful task completion and distills a knowledge entry that
records *what was tried and what worked* -- the task signature, the approach taken, the tool
sequence, wall-clock duration, token cost, the outcome, and a reusable pattern -- so later tasks
can start from a proven recipe instead of re-deriving one. No user action is required: the hook
is attached to the task executor's completion path and fires on every finish, and the same path
is reachable on demand through an internal command.

Today that signal is being thrown away. Roughly 321 tasks run per day and the knowledge base
holds 0 entries, so every run re-pays the cost of discovery. The pipeline below closes that gap.

Extraction
^^^^^^^^^^

On completion the hook runs a lightweight extractor over the finished task and pulls seven fields
out of it -- ``task_signature``, ``approach_taken``, ``tool_sequence``, ``duration_ms``,
``token_cost``, ``outcome``, ``reusable_pattern`` -- and normalizes them into a single structured
record. Normalization lower-cases tool names, strips volatile arguments (timestamps, ids,
absolute paths), and coerces ``duration_ms`` and ``token_cost`` to integers. ``tool_sequence``
order is part of the signal and is never sorted. ``outcome`` is one of ``success``,
``partial``, or ``failure``. The extractor is deliberately cheap -- it reads from the task's
existing trace and never re-runs a tool -- and it fails open: an extraction error is logged and
the completion path proceeds untouched.

Storage
^^^^^^^

Entries are stored as JSON Lines under ``knowledge/entries/``. One file per task family, named
after the SHA1 hash of its ``task_signature``, so lookup on write is a single path check with no
scan::

    knowledge/entries/3d1a5f9c8b2e47a0d6c1b8f4e2a90753c6d1ef24.jsonl

Each file holds one JSON object per line::

    {
      "signature_hash":    "3d1a5f9c8b2e47a0d6c1b8f4e2a90753c6d1ef24",
      "task_signature":    "sql.generate",
      "approach_taken":    "schema-first",
      "tool_sequence":     ["schema.describe", "sql.generate", "sql.validate"],
      "duration_ms":       12500,
      "token_cost":        4821,
      "outcome":           "success",
      "reusable_pattern":  "Describe the schema before generating SQL, then validate against a sample.",
      "seen_count":        3,
      "last_used":         "2024-05-01T12:00:00Z"
    }

``signature_hash`` is ``sha1(task_signature)`` and is the deduplication key; ``task_signature``
is kept alongside it so entries stay readable without recomputing the hash.

Merge on duplicate
^^^^^^^^^^^^^^^^^^

When the extractor finishes, it hashes the task signature and checks whether an entry already
exists. If it does, the run is *not* appended. Instead the existing entry is rewritten in place
with:

* ``seen_count`` incremented by one -- the number of times this signature has completed;
* ``last_used`` updated to the current UTC timestamp (RFC 3339);
* ``approach_taken``, ``tool_sequence``, ``duration_ms``, ``token_cost``, ``outcome``, and
  ``reusable_pattern`` replaced with the values from the most recent run, so the stored recipe
  reflects what worked last rather than what worked first.

Merges are written to a temporary file and renamed over the original, so a crash mid-write leaves
the previous entry intact. The effect is that a task family seen 321 times a day occupies one
file with a high ``seen_count`` rather than 321 near-identical lines, and ``seen_count`` /