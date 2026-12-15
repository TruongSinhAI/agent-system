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
      "id":          "kn_01JQZ...",
      "signature":   "apply_edit::read_file>apply_edit>run_shell",
      "plan":        "read the target, apply_edit the hunk, re-run pytest -k edit",
      "tools":       ["read_file", "apply_edit", "run_shell"],
      "latency_ms":  2914,
      "tokens":      5994,
      "seen_count":  1,
      "created_at":  "2024-05-14T09:12:44Z",
      "last_used_at":"2024-05-14T09:12:44Z"
    }

Deduplication is by embedding similarity, not by key: the signature plus plan is embedded and compared
against existing entries in the store, and anything scoring at or above a threshold of 0.92 is treated
as the same learning. A match does **not** insert a duplicate; it increments ``seen_count`` and moves
``last_used_at`` to the current timestamp, leaving ``plan``, ``tools``, ``latency_ms`` and ``tokens``
as first recorded. Only entries below the threshold are appended.

Writes are append-only to ``knowledge/entries.jsonl``, one JSON object per line, with the schema
``{id, signature, plan, tools, latency_ms, tokens, seen_count, created_at, last_used_at}``. A
duplicate match rewrites the matched line in place with the bumped ``seen_count`` and ``last_used_at``
rather than appending a second copy.

Per-task-type knowledge capture
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

A fourth hook runs after every task completes and captures a structured record of the run itself,
sharded by task type. The serialized payload is exactly::

    {
      "task_type":         "apply_edit",
      "inputs_summary":    "edit fl

Automatic knowledge-capture hook
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

A fifth hook runs at the end of every **successful** task and writes a structured entry to the
knowledge base. It is exposed as a single function::

    capture(task_result) -> Entry

The entry it builds carries the task signature -- the hash of the normalized prompt concatenated with
the tool-call sequence actually taken -- plus the inputs, a one-line output summary, ``duration_ms``,
the ``tool_calls`` made in order, ``tokens