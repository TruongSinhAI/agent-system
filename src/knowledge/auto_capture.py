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