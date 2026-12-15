Post-task knowledge-capture hook.

Runs automatically after every successful task completion and distills a knowledge entry that
records *what triggered the task, what was asked for, what was run, and whether the result held up* --
the task signature, the intent keywords it was reached through, the approach that worked, the tools and
parameters used, the cost of the run, and a usefulness score that grows as later tasks reuse it -- so
later tasks can start from a proven recipe instead of re-deriving one. No user action is required: the
extractor is attached to the task executor's completion path and fires on every finish.

Today that signal is being thrown away. Roughly 578 tasks run per day and the knowledge base holds 0
entries, so every run re-pays the cost of discovery. The pipeline below closes that gap: one normalized
JSON file per completed task under ``knowledge/entries/``, plus a merge path that folds near-duplicates
into the entry they resemble instead of appending a new one.

Trigger point
^^^^^^^^^^^^^

The capture call is wired to the *end of the task runner's success path* -- the branch taken after a
task reports completion, immediately before the runner returns its result to the caller. It is not
attached only to the failure branch: failures are the smaller and less reusable signal, and the entries
that pay off later are the ones describing how a task that worked was actually accomplished. Because
the hook sits on the shared finish path, it fires for every one of the ~578 tasks the runner completes
per day, regardless of which executor produced them.

The call is placed after the result is computed and before it is returned, and it is wrapped so that
nothing it raises can alter the task's own outcome. A capture that fails is logged at warning level with
the task id and the stage reached; the completion path proceeds untouched and still returns the original
result.

Record schema
^^^^^^^^^^^^^

Every completed task produces exactly one record, whether or not it produced a usable entry::

    {
      "id":                  "ke_01JQZ...",
      "task_signature":      "file-edit: apply a scoped edit to a Python module and run its tests",
      "intent_keywords":     ["file-edit", "python", "tests"],
      "successful_approach": "locate the module by symbol, apply one scoped edit