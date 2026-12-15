Post-task knowledge-capture hook.

Runs automatically after every successful task completion and distills a knowledge entry that
records *what triggered the task, what was asked for, what was run, and whether the result held up* --
the task signature, the intent keywords it was reached through, the approach that worked, the tools and
parameters used, the cost of the run, and a usefulness score that grows as later tasks reuse it -- so
later tasks can start from a proven recipe instead of re-deriving one. No user action is required: the
extractor is attached to the task executor's completion path and fires on every finish.

Today that signal is being thrown away. Roughly 753 tasks run per day and the knowledge base holds 0
entries, so every run re-pays the cost of discovery. The pipeline below closes that gap: one normalized
JSON file per completed task under ``knowledge/entries/``, plus a merge path that folds near-duplicates
into the entry they resemble -- and, for exact intent matches, a dedupe step that increments
``hit_count`` on the existing entry instead of inserting a new one.

Trigger point
^^^^^^^^^^^^^

The capture call is wired to the *end of the task runner's success path* -- the branch taken after a
task reports completion, immediately before the runner returns its result to the caller. It is not
attached only to the failure branch: failures are the smaller and less reusable signal, and the entries
that pay off later are the ones describing how a task that worked was actually accomplished. Because
the hook sits on the shared finish path, it fires for every one of the ~753 tasks the runner completes
per day, regardless of which executor produced them.

Concretely, the hook runs only when ``status == "success"``; a task that finishes with any other status
returns without touching the store. The call is placed after the result is computed and before it is
returned, and it is wrapped so that nothing it raises can alter the task's own outcome. A capture that
fails is logged at warning level with the task id and the stage reached; the completion path proceeds
untouched and still returns the original result.

Success-path capture hook
^^^^^^^^^^^^^^^^^^^^^^^^^

On every completion with ``status=success``, the hook serializes the run's observable facts into the
knowledge base as a ``pattern`` entry of ``type=success_pattern``, with an embedding computed over the
task signature so that later tasks can be matched to it by similarity rather than by exact string:

* ``task_signature`` -- the normalized description of what was done.
* ``prompt_hash`` -- the hash of the originating prompt, used to group repeats of the same request.
* ``tool_calls`` -- the ordered list of tools invoked, with their parameters.
* ``durations_ms`` -- per-stage and total wall-clock cost of the run.
* ``token_count`` -- prompt plus completion tokens consumed.
* ``output_schema`` -- the shape of the artifact the task produced.
* ``retry_count`` -- how many times the run had to be re-attempted before it succeeded.

Only non-trivial tasks are stored. Two config flags gate the write: ``KB_CAPTURE_SUCCESSES=true``
enables the success-path hook at all, and ``KB_CAPTURE_MIN_DURATION_MS=2000`` discards any run whose
total ``durations_ms`` falls below the threshold, since sub-two-second tasks carry no discovery cost
worth recording. With both flags at their defaults, a fast task that completes in under two seconds is
silently skipped and never reaches the store.

Record schema
^^^^^^^^^^^^^

Every completed task produces exactly one record, whether or not it produced a usable entry::

    {
      "id":                  "ke_01JQZ...",
      "type":                "success_pattern",
      "task_signature":      "file-edit: apply a scoped edit to a Python module and run its tests",
      "intent_keywords":     ["file-edit", "python", "tests"],
      "prompt_hash":         "sha256:9f2c...",
      "tool_calls":          [{"tool": "edit", "params": {"scope": "symbol"}}],
      "durations_ms":        {"total": 4120, "stages": {"edit": 310, "tests": 3600}},
      "token_count":         1840,
      "output_schema":       "python-module",
      "retry_count":         0,
      "successful_approach": "locate the module by symbol, apply one scoped edit, re-run tests"
    }

Automatic knowledge-write hook
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Immediately after that entry is built, a second hook writes it out. It fires at the end of every
successful task -- the same finish path described above, one step later -- and serializes the run into
a single JSON Lines object appended to ``knowledge/entries/*.jsonl``. The written payload is the
six-field projection of the record above::

    {
      "task_type":      "file-edit",
      "inputs_hash":    "sha256:9f2c...",
      "tool_chain":     ["edit", "pytest"],
      "duration_ms":    4120,
      "token_cost":     1840,
      "output_summary": "scoped edit to python-module, tests green on first re-run"
    }

``task_type`` is the leading token of ``task_signature``.

Post-task outcome hook: ``capture_task_outcome``
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

A second, broader hook is attached to the same completion path and covers *every* completed task, not
only the successful ones: ``capture_task_outcome(task, result)``. It runs after the runner has a final
``result`` in hand and before the result is returned to the caller, and like the hook above it is
wrapped so that any exception it raises is logged and swallowed -- a failed capture never changes the
task's outcome.

When the finished task matches a reusable pattern, the hook writes a structured KB entry::

    {
      "id":               "ke_01JQZ...",
      "task_type":        "file-edit",
      "prompt_signature": "edit {{symbol}} in {{module}} and run {{test_selector}}",
      "tool_sequence":    ["edit", "pytest"],
      "params":           {"scope": "symbol", "runner": "pytest"},
      "duration_ms":      4120,
      "tokens_used":      1840,
      "success":          true,
      "created_at":       "2024-05-14T09:12:44Z",
      "hit_count":        1
    }

``prompt_signature`` is the originating prompt normalized and templated: whitespace collapsed,
identifiers, paths, numbers and other variable slots replaced by ``{{name}}`` placeholders, so that two
runs of the same request against different files collapse to one signature. ``tool_sequence`` is the
ordered list of tools invoked, and ``params`` the parameters passed to them. ``success`` mirrors the
task's own status, so failed runs are recorded too and can later be read as negative examples.

Deduplication
^^^^^^^^^^^^^

Entries are keyed by the hash of ``(task_type + tool_sequence + prompt_signature)``. Before writing, the
hook looks that key up in the in-memory index; on a match it does *not* insert a new record. Instead it
increments ``hit_count`` on the existing entry and appends the new run's ``duration_ms`` to that entry's
duration samples, leaving ``created_at`` and the original ``params`` untouched. Only genuinely new keys
produce a new line, which is what keeps the store from filling with one record per repeat of a routine
task.

Frequency gate

Automatic post-task capture hook
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

On top of the hooks above, an automatic post-task capture hook runs after every successful task and
writes one structured entry to the knowledge base. It is attached to the same success branch of the
runner's completion path, fires unconditionally on finish, and never blocks or fails the task: any
exception it raises is logged and swallowed. The entry it writes carries the full shape of the run::

    {
      "task_signature":   "file-edit:python:tests",
      "inputs":           {"module": "src/edit.py", "symbol": "apply_edit", "test_selector": "-k edit"},
      "final_output":     {"path": "src/edit.py", "schema": "python-module", "tests": "pass"},
      "tool_calls":       ["edit", "pytest"],
     