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

SuccessTraceCollector
---------------------
A third collector, :class:`SuccessTraceCollector`, runs on **every** completed
task — success or failure — and writes a richer record to the knowledge base
than the pattern collector does.  Where the pattern collector keeps only the
shape of the run, this one keeps the shape plus its cost and a short account of
what made it work::

    {
        "task_signature":  "<normalised intent + tool call sequence>",
        "tools_used":      ["<tool or API>", ...],
        "total_latency_ms": <int>,
        "token_cost":       <int>,
        "retry_count":      <int>,
        "what_worked":     "<1-3 sentence summary of the strategy that succeeded>"
    }

``task_signature`` is the normalised intent concatenated with the ordered tool
call sequence, so two runs that phrase the intent differently but take the same
path still collapse to the same signature.  ``what_worked`` is the free-text
account and is the only field written by the model rather than derived from the
trace.

Deduplication is **not** by exact signature.  The signature is embedded and
compared against the existing corpus by cosine similarity; a candidate whose
similarity to an existing entry exceeds **0.92** is merged into that entry
rather than appended, incrementing its ``seen_count`` field.  Only a candidate
that matches nothing above the threshold appends a new row, with ``seen_count``
seeded at ``1``.  The threshold is deliberately loose enough that reworded
intents and reordered-but-equivalent tool sequences land on the same row, while
genuinely different strategies stay separate.

Storage is a local SQLite database with a ``sqlite-vec`` vector index over the
signature embeddings, so the store needs no external services — no vector
database, no embedding server, no network hop.  Two methods are exposed on
:class:`KnowledgeStore`::

    from src.core.knowledge import KnowledgeStore

    store = KnowledgeStore("knowledge/store.sqlite")

    store.upsert(entry)
    hits = store.query("reorder the ledger then post the journal entry", k=5)

``KnowledgeStore.upsert(entry)`` embeds ``task_signature``, runs the similarity
check described above, and either merges into the nearest row (incrementing
``seen_count``) or inserts a new one.  ``KnowledgeStore.query(text, k=5)``
embeds the query text and returns the ``k`` nearest entries from the
``sqlite-vec`` index, so retrieval is a single local query against the same
file that ``upsert`` writes.

SuccessTraceCollector is wired into the completion path alongside the other two
collectors and is registered unconditionally, without a confidence gate::

    from src.core.knowledge import SuccessTraceCollector

    trace_collector = SuccessTraceCollector(store)

    def on_task_complete(result: TaskResult):
        trace_collector.record(result)

As with the other hooks the call is non-blocking: the record is buffered and
flushed on a batch boundary, so the completion path performs no synchronous
write and no synchronous embedding.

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

A nightly job, ``scripts/consolidate_knowledge.py``, then