Post-task knowledge-capture hook.

Runs automatically after every successful task completion and distills a knowledge entry that
records *what triggered the task, what was planned, what was run, and whether the result held up* --
the task signature, the digest of inputs and outputs, the plan that was followed, the tool sequence,
the cost of the run, the outcome, and the reusable pattern it represents -- so later tasks can start
from a proven recipe instead of re-deriving one. No user action is required: the hook is attached to
the task executor's completion path and fires on every finish, and the same path is reachable on
demand through an internal command.

Today that signal is being thrown away. Roughly 551 tasks run per day and the knowledge base holds 0
entries, so every run re-pays the cost of discovery. The pipeline below closes that gap: one
append-only line per completed task in ``knowledge/entries.jsonl``, plus a backfill path that seeds
the store from recent history.

Trigger point
^^^^^^^^^^^^^

The capture call is wired to the *end of the task runner's success path* -- the branch taken after a
task reports completion, immediately before the runner returns its result to the caller. It is not
attached only to the failure branch: failures are the smaller and less reusable signal, and the
entries that pay off later are the ones describing how a task that worked was actually accomplished.
Because the hook sits on the shared finish path, it fires for every one of the ~551 tasks the runner
completes per day, regardless of which executor produced them.

The call is placed after the result is computed and before it is returned, and it is wrapped so that
nothing it raises can alter the task's own outcome. A capture that fails is logged at warning level
with the task id and the stage reached; the completion path proceeds untouched and still returns the
original result.

Record schema
^^^^^^^^^^^^^

Every completed task persists exactly one record, whether or not it produced a usable entry::

    {
      "id":                 "ke_01JQZ...",
      "timestamp":          "2024-06-11T14:03:22Z",
      "task_type":          "file-edit",
      "prompt_hash":        "9f2c1ab4",
      "inputs_digest":      "sha256:1c9e...",
      "plan_steps":         ["locate target file", "apply edit", "run tests"],
      "tool_calls":         ["read_file", "edit_file", "run_tests"],
      "outputs_digest":     "sha256:7ab4...",
      "duration_ms":        48210,
      "tokens":             {"in": 18340, "out": 2210},
      "verification_result": "passed",
      "tags":               ["file-edit", "python", "tests"]
    }

Field notes:

``id``
    Monotonic, sortable, and unique; generated at write time so backfilled entries do not collide
    with live ones.

``timestamp``
    UTC, second resolution, taken from the completion event rather than the write, so replayed
    entries sort into their original position.

``task_type``
    The classification the runner already computed, carried through unchanged.

``prompt_hash``
    A short stable hash of the normalized intake prompt -- volatile arguments stripped -- used to
    group entries that describe the same request shape.

``inputs_digest`` / ``outputs_digest``
    Content digests over the task's inputs and resulting artifacts. Digests rather than payloads:
    enough to detect that two entries describe equivalent work and to detect drift, without storing
    file contents in the knowledge base.

``plan_steps``
    The plan as executed, in order, truncated to the steps the runner actually attempted.

``tool_calls[]``
    Tool names only, lower-cased, volatile arguments stripped, de-duplicated while preserving
    first-seen order, because the order in which tools were reached is part of the signal.

``duration_ms`` / ``tokens``
    Wall-clock cost and token accounting for the run, so a recipe's price is visible before it is
    reused.

``verification_result``
    ``passed``, ``failed``, or ``not_run``. It is left as ``not_run`` rather than guessed at when the
    trace shows no verification step was executed; an entry that claims a check it never ran is
    worse than one that admits it skipped the check.

``tags[]``
    Small controlled vocabulary derived from task type, touched file kinds, and the task signature.

Extraction
^^^^^^^^^^

On completion the hook runs a lightweight extractor over the finished task and pulls the fields that
go into the record, normalizing them into the schema above. Normalization lower-cases tool names,
strips volatile arguments (timestamps, ids, absolute paths), and de-duplicates ``tool_calls`` while
preserving first-seen order. The extractor is deliberately cheap -- it reads from the task's existing
trace and never re-runs a tool -- and it fails open: an extraction error is logged and the completion
path proceeds untouched. If a field cannot be recovered it is written as empty or ``not_run`` rather
than omitted, so every line in the store has the same shape and can be parsed without special cases.

Storage
^^^^^^^

Records are appended to ``knowledge/entries.jsonl``, one JSON object per line, no rewriting of prior
lines. Appends are serialized through a single writer so concurrent completions cannot interleave a
partial line. A malformed line -- from a crash mid-write, or from an older schema -- is skipped on
read and counted, never treated as fatal.

Backfill
^^^^^^^^

The capture command accepts ``--backfill``, which replays the last 7 days of task logs and writes one
entry per completed task found, using the same extractor and the same schema as the live path. At the
current rate this seeds roughly 3,800 initial entries, which is what moves the knowledge base off
zero and makes retrieval useful on the first day rather than the thousandth.

Backfill replays in chronological order so entries arrive in timestamp order, derives ``timestamp``
from each log record rather than from replay time, and is idempotent: a task already present by
``prompt_hash`` and ``inputs_digest`` is skipped, so re-running the flag after a partial run does not
duplicate the store. ``--backfill`` is the only path that reads historical logs; the live hook never
scans them.

Verification
^^^^^^^^^^^^

The hook is exercised by three checks that run before it is enabled: a unit test that a synthetic
completed task produces exactly one well-formed line; a test that an extractor failure leaves the
task's result unchanged and is logged; and a dry run of ``--backfill`` against a copy of the logs
that reports the entry count it would write and writes nothing.