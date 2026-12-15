Post-task learning pipeline.

After every task completes, an extractor turns the task record into a
structured `KnowledgeEntry` which is:

  1. appended to ``data/knowledge_base/entries.jsonl`` (JSONL, one entry/line),
  2. indexed into a SQLite FTS5 table at ``data/knowledge_base/index.db`` for
     keyword + tag retrieval,
  3. kept bounded by an LRU-by-recency eviction policy (max 5000 entries) so the
     knowledge base compounds without unbounded growth.

On top of that, an auto-extraction pass runs after *every* completed task (not
only failures): ``KnowledgeExtractor.extract(task_record)`` parses the task's
prompt, plan, tool calls and final output and emits typed ``CandidateEntry``
objects carrying ``{category, trigger_pattern, procedure, confidence,
source_task_id}``.  Candidates scoring >= 0.7 are auto-committed to
``kb/entries/`` as JSON; those scoring 0.4-0.7 are parked in ``kb/pending/``
for human review.  Wire the pass into the task lifecycle with
``wire_into_scheduler(scheduler)`` (or ``scheduler.add_post_completion_hook(
PostCompletionHook().run)``) from ``src/core/scheduler.py`` so it fires for all
318 daily tasks.

Typical use::

    from learning.pipeline import LearningPipeline, PostCompletionHook

    pipeline = LearningPipeline()
    hook = PostCompletionHook(pipeline=pipeline)

    def on_task_done(task):
        pipeline.learn(task)          # extract -> persist -> index -> evict

    pipeline.recall("refactor sql migrations", tags=["sql"], limit=5)

    # src/core/scheduler.py
    wire_into_scheduler(scheduler)    # post-completion callback, every task

Automatic post-task extraction (``knowledge.auto_extract``)
-----------------------------------------------------------

A second, self-contained hook runs after *every successful* task completion.
``PostTaskAutoExtractor`` pulls four things out of the completed task record:

  * the task **prompt** (``prompt`` / ``instruction`` / ``query``),
  * the **final output** (``output`` / ``final_output`` / ``result``),
  * the

Automatic post-task knowledge distillation (``learning.distill``)
----------------------------------------------------------------

A third hook distills *every* completed task -- successful or not -- into
durable, reusable knowledge.  On task completion the scheduler hands the raw
record to ``distill_task()``, which serializes it into a ``TaskRecord`` and
passes it to ``extract_entries()``.

The serialized record carries four sections:

  * ``spec``      -- the task spec (category, prompt, input signature, params),
  * ``trace``     -- the full tool-call trace (tool name, args, result, status,
                    latency, in call order),
  * ``output``    -- the final output as delivered to the caller,
  * ``retries``   -- any retry attempts, each with the failure reason, the
                    correction applied, and the attempt index.

``extract_entries(record) -> list[KnowledgeBase]`` then emits zero or more
entries, each typed as one of:

  * ``pattern``      -- a recurring trigger/situation and how it was resolved,
  * ``tool_recipe``  -- an ordered, reusable sequence of tool calls that worked,
  * ``pitfall``      -- a failure observed in the trace or retries, with the
                       correction that avoided it.

Every emitted entry carries the full provenance and lifecycle metadata::

    KnowledgeBase(
        type="tool_recipe",                 # pattern | tool_recipe | pitfall
        source_task_id=record.task_id,      # task this was distilled from
        trigger_conditions={                # when this entry applies
            "category": record.spec["category"],
            "input_signature": record.spec["input_signature"],
        },
        resolution="...",                   # what actually worked
        confidence=0.5,                     # starts at 0.5, moves with evidence
        hit_count=0,                        # incremented on every retrieval/use
        last_used_at=None,                  # set on first retrieval or use
    )

Entries are written through ``KnowledgeBase.add(entry, dedupe=True)``.  With
``dedupe=True`` the store embeds the entry's ``trigger_conditions`` +
``resolution`` and merges any near-duplicate whose embedding similarity is
>= 0.92, folding the incoming evidence into the existing entry (bumping
``confidence``, appending ``source_task_id`` to its provenance list) instead of
storing a second copy.  Below the threshold the entry is stored as new.

The hook is wired into the task-completion path and runs **asynchronously and
non-blocking** -- it is never allowed to delay or fail the task itself -- with
a hard **5 second timeout** after which distillation is abandoned and the
record is dropped (logged, never raised)::

    from learning.distill import distill_task, wire_distillation

    # non-blocking, bounded at 5s
    wire_distillation(scheduler, kb=kb, timeout=5.0)

    # or attach directly
    scheduler.add_post_completion_hook(
        lambda record: distill_task(record, kb=kb, timeout=5.0),
    )

    # explicit form
    record = serialize_task(task)              # spec + trace + output + retries
    for entry in extract_entries(record):
        kb.add(entry, dedupe=True)             # merge at 0.92 similarity

``hit_count`` and ``last_used_at`` are maintained on retrieval, so the store
self-prioritizes: entries that keep firing rise in ``confidence`` and recency,
while stale ones are reclaimed by the existing LRU-by-recency eviction policy.

Success patterns (``learning.success_pattern``)
-----------------------------------------------

A fourth hook, ``SuccessPatternExtractor``, learns from what *worked*.  For
every task marked successful it serializes a compact procedure fingerprint and
stores it in the knowledge store as a ``procedure`` entry with
``confidence=0.5``:

  * ``task_type``                    -- normalized task category,
  * ``normalized_prompt_embedding``  -- embedding of the cleaned prompt,
  * ``tool_call_sequence``           -- ordered tool names actually invoked,
  * ``args_schema``                  -- inferred argument schema for that
                                        sequence,
  * ``duration_ms``                  -- wall-clock cost of the successful run,
  * ``retry_count``                  -- retries needed before success,
  * ``output_checksum``              -- checksum of the final output, used as a
                                        cheap identity for the result shape.

Deduplication is cosine similarity against existing ``procedure`` entries: a
match **above 0.92** is treated as the same procedure, so instead of inserting a
duplicate the store increments ``hit_count`` and recomputes confidence as
``min(0.99, 0.5 + 0.05 * hit_count)``.  Anything at or below the threshold is
inserted as a new entry at ``confidence=0.5``.

``retrieve_procedure(task_type, k=3)`` returns the top-``k`` procedures for a
task type, ranked by ``confidence`` then recency, for retrieval-augmented
prompting::

    from learning.success_pattern import SuccessPatternExtractor, wire_extractor

    extractor = SuccessPatternExtractor(kb=kb)

    # post-task hook: serialize -> dedupe/merge -> persist
    wire_extractor(scheduler)
    # or: scheduler.add_post_completion_hook(extractor.run)

    # retrieval-augmented prompting
    procedures = kb.retrieve_procedure("sql_migration_refactor", k=3)
    prompt = render_with_procedures(task_prompt, procedures)

Because the procedure store is currently empty, it is seeded by a one-off
back-fill over the last 30 days of task logs.  The back-fill streams the logs,
reuses the same serializer and the same 0.92 cosine deduplication rule, and
replays each successful task so that repeated procedures accumulate
``hit_count`` (and therefore confidence) rather than being stored repeatedly --
with 486 tasks logged today alone, the historical corpus is large enough to
populate the store before the hook is relied on.