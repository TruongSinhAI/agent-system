Post-task knowledge-capture hook.

Runs automatically after every successful task completion and distills a knowledge entry that
records *what triggered the task, what worked, and what to watch out for* -- the trigger pattern,
the task type, the winning approach, the tools used, the pitfalls avoided, and the verification
step -- so later tasks can start from a proven recipe instead of re-deriving one. No user action is
required: the hook is attached to the task executor's completion path and fires on every finish,
and the same path is reachable on demand through an internal command.

Today that signal is being thrown away. Roughly 321 tasks run per day and the knowledge base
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

Deduplication by similarity
^^^^^^^^^^^^^^^^^^^^^^^^^^^

Exact-hash matching is not enough here: two runs of the same task family rarely word their trigger
identically. Instead the hook embeds ``trigger_pattern``, ``task_type``, and ``winning_approach``
into a single vector and compares it against the vectors already in the index using cosine
similarity. The merge threshold is **0.85**::

    similarity(current, existing) >= 0.85  ->  merge into the existing entry
    similarity(current, existing) <  0.85  ->  append as a new entry

The threshold is conservative on purpose. Below 0.85 the entries usually describe genuinely
different work, and folding them together produces a recipe that half-applies to both. Entries
sitting near the boundary are the ones worth reviewing, so the importer records the similarity
score of the winning match in ``merged_from`` for later audit.

Storage
^^^^^^^

Entries are stored as JSON Lines under ``knowledge/entries/``. One file per entry family, named
after the SHA1 hash of its normalized ``trigger_pattern``, so lookup on write is a single path
check with no scan::

    knowledge/entries/3d1a5f9c8b2e47a0d6c1b8f4e2a90753c6d1ef24.jsonl

Each file holds one JSON object per line::

    {
      "trigger_pattern":    "regenerate report after schema change",
      "task_type":          "sql.generate",
      "winning_approach":   "schema-first",
      "tools_used":         ["schema.describe", "sql.generate", "sql.validate"],
      "pitfalls_avoided":   ["selecting before describing the new columns"],
      "verification_step":  "validate generated SQL against a sample of the new schema",
      "embedding":          [0.0213, -0.4471, 0.1180, "..."],
      "seen_count":         3,
      "last_used":          "2024-05-01T12:00:00Z"
    }

``embedding`` is stored alongside the text so retrieval never has to re-embed the corpus, and
``seen_count`` / ``last_used`` give a cheap popularity signal for ranking.

Merge on duplicate
^^^^^^^^^^^^^^^^^^

When the extractor finishes and a match clears the 0.85 threshold, the run is *not* appended.
Instead the existing entry is rewritten in place with:

* ``seen_count`` incremented by one -- the number of times this entry has matched a completed task;
* ``last_used`` updated to the current UTC timestamp (RFC 3339);
* ``winning_approach``, ``tools_used``, ``pitfalls_avoided``, and ``verification_step`` replaced
  with the values from the most recent run, so the stored recipe reflects what worked last rather
  than what worked first;
* ``embedding`` refreshed as an exponential moving average of the old and new vectors, which keeps
  the representative drift with the family instead of snapping to a single run.

Merges are written to a temporary file and renamed over the original, so a crash mid-write leaves
the previous entry intact. The effect is that a task family seen 321 times a day occupies one file
with a high ``seen_count`` rather than 321 near-identical lines.

Retrieval at task start
^^^^^^^^^^^^^^^^^^^^^^^

The same index backs a retrieval hook on the task executor's start path. Before the first tool call
the executor embeds the incoming request's trigger text and queries ``knowledge/entries/`` for the
**top-3** entries by cosine similarity, dropping anything below the same 0.85 threshold. Those
entries are injected into the prompt as a short block -- winning approach, tools used, pitfalls
avoided, verification step -- ordered by similarity, with ``seen_count`` surfaced so the agent can
tell a well-worn recipe from a one-off. Retrieval is best-effort and fails open: an index error, an
empty KB, or an embedding failure all degrade to an unannotated prompt rather than blocking the
task.

Seed from existing logs
^^^^^^^^^^^^^^^^^^^^^^^

A knowledge base built only from today forward would take weeks to be useful, so the store is
backfilled from history::

    sysctl knowledge import --from logs/

The command walks the last 30 days of logs under ``logs/``, replays them through the same
extractor and the same 0.85 merge path used at completion time, and writes the result into
``knowledge/entries/*.jsonl``. It is idempotent -- re-running it over the same window merges rather
than duplicates -- and accepts ``--since`` / ``--until`` to narrow the window and ``--dry-run`` to
print the entries it would write without touching the store. Once the backfill completes, the
retrieval hook has something to return on the very first task it sees.