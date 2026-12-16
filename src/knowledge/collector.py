SuccessPatternCollector
-----------------------
A second collector, :class:`SuccessPatternCollector`, runs post-task and writes
one KB entry per completed task whenever the run matches a reusable signature.
It is deliberately independent of the failure-oriented capture above: it fires on
every recorded success, not just failures, so the corpus of recurring shapes is
not skewed towards the runs that happened to error out::

    {
        "task_type":              "<executor category>",
        "normalized_prompt_hash": "<sha256 of the normalised prompt>",
        "tool_sequence":          ["<tool or agent>", ...],
        "params":                 { "<key>": "<value>", ... },
        "duration_ms":            <int>,
        "output_schema":          "<schema of the returned payload>",
        "timestamp":              "<ISO-8601 timestamp>"
    }

The entry is written only when the run matches a reusable signature; runs that
match nothing are dropped rather than recorded, so the file stays a record of
settled behaviour rather than a log of every attempt.

Deduplication is by ``normalized_prompt_hash``.  A completion whose hash already
exists does **not** create a new row: the existing entry is located and its
``seen_count`` field is incremented in place, with ``timestamp`` refreshed.  Only
a first sighting of a hash appends, with ``seen_count`` seeded at ``1``.  The
effect is one row per recurring task shape rather than one row per execution, so
a shape seen two hundred times is a single line carrying ``seen_count: 200``.

Recording is gated by ``collector.should_record(result)``, which returns true
only for tasks above a complexity threshold of **two or more tool calls**.  A
single-tool run is not worth a row, so the gate keeps the KB signal-dense rather
than noisy::

    def should_record(self, result: TaskResult) -> bool:
        return len(result.tool_calls) >= 2

The collector is wired into the task completion hook in
``src/agent/runner.py`` so that it fires on every qualifying success, not just
failures::

    from src.core.knowledge import SuccessPatternCollector

    collector = SuccessPatternCollector("knowledge/patterns.jsonl")

    def on_task_complete(result: TaskResult):
        if collector.should_record(result):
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
        "outcome_notes":     "<free-text

KnowledgeCollector
------------------
A fourth collector, :class:`KnowledgeCollector`, runs as a post-task hook on
**every** completed task — success or failure alike — and extracts one
structured entry per run into the knowledge base::

    {
        "task_id":          "<uuid4 of the task run>",
        "task_type":        "<executor category>",
        "input_signature":  "<sha256 of the normalised prompt + task category>",
        "approach_taken":   "<short free-text description of the strategy taken>",
        "tool_calls_used":  ["<tool or agent>", ...],
        "duration_ms":      <int>,
        "tokens_used":      <int>,
        "outcome":          "<success | failure | partial>",
        "reusable_rule":    "<1-2 sentence rule distilled from this run>"
    }

``input_signature`` is the hash of the normalised prompt concatenated with the
task category, so it collapses rewordings of the same request while keeping
different categories of work apart.  ``reusable_rule`` is the only field written
by the model rather than derived from the trace; the remainder is read straight
off the completed task.

Entries are written to ``knowledge/entries.jsonl`` and deduplicated on the key
``task_type + input_signature``.  A run whose key already exists does **not**
append a second line: the existing entry is located and its ``seen_count`` field
is incremented in place, with ``outcome`` and ``reusable_rule`` refreshed to the
latest run.  Only a first sighting of a key appends, with ``seen_count`` seeded
at ``1``.  The effect is one line per recurring task shape rather than one line
per execution, so a shape seen fifty times is a single line carrying
``seen_count: 50``.

The collector exposes a single ingest method, ``collector.ingest(task_result)``,
which performs the extraction, the dedupe lookup and the append-or-increment in
one call::

    from src.core.knowledge import KnowledgeCollector

    collector = KnowledgeCollector("knowledge/entries.jsonl")

    collector.ingest(task_result)

There is no gate and no confidence threshold: unlike :class:`SuccessPattern