Automatic capture hook
^^^^^^^^^^^^^^^^^^^^^

Alongside the write paths above, an automatic capture hook runs at task completion and turns the task
record itself into candidate learnings. It is attached to the same finish path, fires once per
completed task, and never blocks or fails the task: any exception it raises is logged and swallowed.

The hook scans the task record for four classes of candidate learning:

* tool or command invocations that succeeded only after a retry, since the retry is where the actual
  fix is recorded;
* user corrections -- turns in which the user restated or amended the request;
* explicit "remember this" phrases in the transcript, which are captured verbatim;
* any key→value pair parsed out of the task's output, which becomes a candidate fact.

Each candidate is written through ``KBEntry.put`` with its ``kind`` inferred heuristically from the
class it came from (``retry-fix``, ``correction``, ``directive``, ``fact``) and with ``confidence``
seeded at 0.55, so nothing is admitted at full trust on first sighting::

    {
      "id":         "ke_01JQZ...",
      "kind":       "retry-fix",
      "key":        "pytest -k edit::flake8-import-order",
      "value":      "run pytest with -k edit after apply_edit; import-order failures clear on re-run",
      "source":     "task_01JQZA...",
      "confidence": 0.55,
      "use_count":  1,
      "created_at": "2024-05-14T09:12:44Z"
    }

Deduplication is by normalized key -- whitespace collapsed, case folded, paths and identifiers
reduced to their trailing segment -- so two runs that differ only in the file they touched collide. On
a collision the hook does *not* overwrite: it bumps ``use_count`` and nudges ``confidence`` by +0.1,
capped at 0.99, leaving ``value``, ``kind`` and ``created_at`` untouched. Only genuinely new keys
produce a new entry.

Every write emits a ``kb_captured`` event carrying the entry id, so captures are auditable and
reversible::

    kb_captured {"id": "ke_01JQZ...", "kind": "retry-fix", "key": "pytest -k edit::flake8-import-order"}

The same id is what ``kb undo <id>`` takes, which removes the entry and its event from the store and
leaves the task record untouched.

Post-task telemetry record
^^^^^^^^^^^^^^^^^^^^^^^^^^

A second hook runs on the same finish path and writes a structured record for **every** completed
task -- successes as well as failures -- into ``knowledge/auto/``, one JSON file per task signature::

    {
      "task_signature":     "9f2c1e7b4a3d8c6051e2f0b7a4d3c9e8f7b6a504",
      "task_type":          "apply_edit",
      "tools_invoked":      ["read_file", "apply_edit", "run_shell"],
      "input_tokens":       4821,
      "output_tokens":      1173,
      "duration_ms":        2914,
      "retry_count":        1,
      "output_schema_hash": "sha1:3d1f9a...",
      "timestamp":          "2024-05-14T09:12:44Z",
      "success":            true
    }

``task_signature`` is the sha1 of ``task_type`` concatenated with the normalized input template
(literals kept, variable spans replaced by a ``{}`` placeholder, whitespace collapsed), so all runs of
the same shape of task share one file. ``output_schema_hash`` is the sha1 of the sorted key structure
of the task's output, which lets callers tell a re-shaped result from a merely re-run one.

Deduplication is by ``task_signature``. Alongside the per-task file, a rolling aggregate is kept in
``knowledge/auto/index.jsonl``, one line per signature::

    {"task_signature": "9f2c1e7b...", "count": 37, "p50_duration_ms": 2410, "p95_duration_ms": 6180, "last_seen": "2024-05-14T09:12:44Z"}

``count`` increments on every completion; ``p50_duration_ms`` and ``p95_duration_ms`` are recomputed
over the retained duration window; ``last_seen`` is overwritten with the newest timestamp. The
per-task file is overwritten in place for its signature, so the index is the durable history and the
file is the latest instance.

The hook is gated behind a config flag in ``config/system.yaml``::

    knowledge:
      auto_capture: true

When the flag is false nothing is written and no aggregate is touched. The hook is not run inline: it
is queued and flushed as a background job every 50 completed tasks, so it adds no latency to the hot
path. A flush that is interrupted simply re-queues its batch, since both the per-task file and the
index line are idempotent with respect to ``task_signature``.

Automatic post-task knowledge writer
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

A third hook, registered on the task executor's ``on_success`` callback, writes a durable knowledge
entry for every completed task -- not only failures. Because it hangs off ``on_success`` rather than
the general finish path, the currently-empty knowledge base begins filling from today's 1065 tasks
onward; nothing is back-filled for tasks that completed before the callback was wired.

Each entry serializes the winning plan rather than the full transcript: the task signature (normalized
intent concatenated with the tool sequence actually taken), the prompt/plan that won the selection,
the tools used in order, wall-clock latency, token cost, and a one-line outcome summary::

    {
      "id":          "kn_01J

Automatic knowledge-capture hook
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

A fourth hook runs after every successful task and captures a distilled, reusable learning rather
than a raw record. It extracts five things from the completed run -- ``task_type``, an
``inputs_hash`` over the normalized request, the ``tool_sequence`` actually taken, wall-clock
``duration``, and an ``output_signature`` over the result shape -- and writes a distilled entry to
the knowledge base::

    {
      "id":                "kn_01JQZ...",

AutoCapture pipeline
^^^^^^^^^^^^^^^^^^^^

A fifth hook, the AutoCapture pipeline, runs at the end of every completed task and writes a
structured knowledge entry only when the task matches a reusable pattern. It is wired into the task
lifecycle hook in ``src/core/executor.py`` as::

    on_task_complete -> auto_capture.ingest(task_trace)

``ingest`` receives the full task trace and emits an entry of this shape::

    {
      "id":                    "kn_01JQZ...",
      "task_type":             "apply_edit",
      "intent_signature":      "sha1:7c4e1b...::entity[repo, path]",
      "winning_prompt_variant": "v3-concise",
      "tool_sequence":         ["read_file", "apply_edit", "run_shell"],
      "params":                {"strict": true, "timeout_ms": 30000},
      "duration_ms":           2914,
      "token_cost":            5994,
      "retry_count":           0,
      "created_at":            "2024-05-14T09:12:44Z",
      "use_count":             1,
      "success_count":         1
    }

``intent_signature`` is the hash of the normalized prompt with entity slots kept as named placeholders
(``{repo}``, ``{path}``, …), so two runs that differ only in the file they touched collapse to one
signature while genuinely different intents do not.

A write is gated on three conditions, all of which must hold:

* the ``task_type`` has been seen at least twice, so a one-off shape is not promoted;
* ``duration_ms`` falls inside the p50–p90 band for that ``task_type``, excluding both trivially fast
  and pathologically slow runs;
* ``retry_count`` is 0, since a

Success-path compact trace capture
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

A sixth hook closes the gap left by the above: it captures on the *success* path only, so that the
knowledge base -- which currently holds 0 entries and has no failures to learn from -- has a signal
source at all. It fires after every task that