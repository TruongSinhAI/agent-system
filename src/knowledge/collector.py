SuccessPatternCollector
-----------------------
A second collector, :class:`SuccessPatternCollector`, runs post-task and writes
one KB entry per completed task whenever the run's confidence is high.  It is
deliberately independent of the failure-oriented capture above: it fires on
every success, not just failures, so the corpus of recurring shapes is not
skewed towards the runs that happened to error out::

    {
        "task_type":    "<executor category>",
        "tool_sequence": ["<tool or agent>", ...],
        "inputs_hash":  "<sha256 of the normalised input payload>",
        "duration_ms":  <int>,
        "retry_count":  <int>,
        "outcome":      "<success / partial / retry-then-success>"
    }

The entry is written only when the completion's confidence is high; low-confidence
runs are dropped rather than recorded, so the file stays a record of settled
behaviour rather than a log of every attempt.

Deduplication is by the ``(task_type, tool_sequence)`` signature.  A completion
whose signature already exists does **not** create a new row: the existing entry
is located and its ``seen_count`` field is incremented in place, with
``duration_ms`` folded into the running mean and ``last_seen`` refreshed.  Only
a first sighting of a signature appends, with ``seen_count`` seeded at ``1``.
The effect is one row per recurring task shape rather than one row per
execution, so a shape seen two hundred times is a single line carrying
``seen_count: 200``.

The collector is wired into the task completion hook in
``src/agent/runner.py`` so that it fires on every success, not just failures::

    from src.core.knowledge import SuccessPatternCollector

    collector = SuccessPatternCollector("knowledge/patterns.jsonl")

    def on_task_complete(result: TaskResult):
        if result.confidence >= HIGH_CONFIDENCE_FLOOR:
            collector.record(result)

The hook sits alongside the existing failure hook and is invoked from the same
completion path, so a successful task is captured by both collectors and a
failed task by the failure collector alone.  As with the reflection hook, the
call is non-blocking: the entry is pushed to the in-process buffer and flushed
on a batch boundary, so the completion path performs no synchronous KB write.

Post-task knowledge capture
---------------------------
A further post-task hook, ``capture_task_knowledge(task)``, runs after **every**
successful task and writes a structured entry to the knowledge base.  The entry
carries the full shape of the run rather than a summary of its tool sequence::

    {
        "id":                "<uuid4>",
        "task_type":         "<executor category>",
        "prompt_signature":  "<normalised prompt signature>",
        "approach":          "<short free-text description of the strategy taken>",
        "tools_used":        ["<tool or agent>", ...],
        "duration_ms":       <int>,
        "token_count":       <int>,
        "outcome_notes":     "<free-text notes on the result>",
        "created_at":        "<ISO-8601 timestamp>",
        "hit_count":         <int>
    }

Deduplication is by a hash of ``task_type`` concatenated with the normalised
``prompt_signature``.  A task whose hash matches an existing row does **not**
append a near-identical entry: the existing row is located and its ``hit_count``
is incremented in place, leaving ``created_at``, ``approach`` and
``outcome_notes`` untouched.  Only a first sighting of a hash appends, with
``hit_count`` seeded at ``1``.  The log therefore holds one row per recurring
task shape, each carrying the number of times that shape has been hit.

The hook is wired into the task executor's success path, immediately after the
task is marked complete and before the result is returned to the caller::

    from src.core.knowledge import capture_task_knowledge

    def execute(task: Task) -> TaskResult:
        result = _run(task)
        if result.success:
            capture_task_knowledge(task)
        return result

Entries are not written one at a time.  ``capture_task_knowledge`` appends to
an in-process buffer and the buffer is batch-flushed to the knowledge base
every **25** tasks, so a burst of completions costs a single write rather than
twenty-five, avoiding I/O churn on the completion path.  The flush is a plain
append of the buffered rows; a process exit before a boundary discards the
unflushed tail, which is accepted because the entries are advisory rather than
authoritative.

Post-task telemetry extraction
------------------------------
Alongside the pattern collector, a post-task knowledge extraction hook runs
after **every** completed task — success or failure — and serialises the run's
observable shape into a JSONL append log at ``data/knowledge/telemetry.jsonl``::

    {
        "task_type":           "<executor category>",
        "prompt_summary":      "<first 200 chars of the normalised prompt>",
        "tools_invoked":       ["<tool or agent>", ...],
        "duration_ms":         <int>,
        "input_hash":          "<sha256 of the normalised input payload>",
        "output_artifact_path": "<path to the run's artefact, or null>",
        "success":             <bool>
    }

The hook is registered on the same completion path as the two collectors above
and appends one line per task; it performs no deduplication of its own, so the
log is a faithful, monotonic record of every execution rather than a summary.
``input_hash`` is the join key used downstream.

A nightly job, ``scripts/consolidate_knowledge.py``, then reads the telemetry
log, groups lines by ``input_hash``, and promotes repeated patterns — those
with ``occurrence >= 3`` — into markdown entries under ``knowledge/patterns/``
carrying frontmatter::

    ---
    slug: <kebab-case slug derived from task_type and prompt_summary>
    pattern: <the recurring tool sequence and prompt shape>
    frequency: <int, the occurrence count>
    last_seen: <ISO-8601 timestamp of the most recent matching run>
    ---

Promotion is idempotent: a pattern already present under a matching ``slug``
has its ``frequency`` and ``last_seen`` updated in place rather than being
written a second time.

The promotion step is exposed on the CLI::

    kb promote --min-occurrences 3 --dry-run

``--min-occurrences`` overrides the promotion threshold and ``--dry-run``
reports which patterns would be promoted or updated without writing anything
to ``knowledge/patterns/``.

The KB is currently seeded from 0 entries, so the collector is backfilled from
the trailing task logs before it starts serving queries::

    kb backfill --days 7

``--days 7`` replays the last seven days of task logs through
:class:`SuccessPatternCollector`, applying the same ``(task_type,
tool_sequence)`` dedupe rule, so replayed completions increment ``seen_count``
on rows already created rather than duplicating them.  The backfill is
idempotent: re-running it over an overlapping window is a no-op for signatures
already present.