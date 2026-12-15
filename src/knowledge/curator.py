Nightly knowledge-base curation and automatic post-task capture.

CLI
---
    system kb curate [--now ISO8601] [--dry-run] [--force-digest]
    system kb curate --capture --task-type TASK_TYPE --intent "how do I rotate a staging DB credential" \
                    [--tools "tool1,tool2"] [--latency-ms N] [--token-cost N] [--retry-count N] \
                    [--inputs-schema FILE] [--output-schema FILE] [--prompt-hash HEX]
    system kb curate --inject --task "how do I rotate a staging DB credential"
    system kb prune --stale-days 30 [--dry-run]

Post-task capture (capture_lesson)
----------------------------------
After every successful task the scheduler serializes a structured `Lesson`
record and upserts it into the knowledge base. The record is keyed by a
similarity hash of `normalized_intent`; an incoming lesson is *merged* into an
existing entry when the embedding cosine similarity of the two normalized
intents is >= 0.92 (CAPTURE_MERGE_SIMILARITY) instead of being appended, so
near-duplicate captures collapse into a single, frequently-reinforced entry.

The KB is capped at 5,000 entries (KB_MAX_ENTRIES). Overflow is resolved by
LRU eviction scored on recency *and* frequency:

    score = recency_weight * recency + frequency_weight * log1p(use_count)

so entries that are old *and* rarely used go first.

Scheduled curation (curate)
---------------------------
`curate(batch_size=50)` is invoked from the task scheduler's idle hook so the
KB grows and stays bounded without manual curation. Each idle pass drains up
to `batch_size` pending lessons, then runs the normal curation pipeline
(cluster -> promote -> archive -> digest) plus eviction, and reports whether
another idle pass is needed.

Pipeline (run_curation)
-----------------------
1. cluster    group KB entries by canonical signature (exact signature key,
              then embedding-similarity merge across near-duplicate signatures)
2. promote    entries with success_count >= 3 and confidence >= 0.8 become
              active playbooks in the 'playbooks' index
3. inject     select_playbooks() retrieves <= 3 playbooks by embedding
              similarity to the incoming task and hard-caps prompt injection
              at 3 playbooks /

Automatic write-back loop (write_back)
--------------------------------------
After each `SUCCESS_VALIDATED` task the executor's post-hook calls
`write_back()`, which extracts the four durable fields from the completed run
and upserts them into the KB:

    (task_type, inputs, winning_strategy, output_schema)

`winning_strategy` is the strategy that produced the validated output (the
last attempt when retries occurred, otherwise the single attempt). The upsert
is deduplicated by embedding similarity, not by exact key: if the cosine
similarity between the incoming `normalized_intent` and an existing entry of
the same `task_type` is > 0.92, the two records are merged and `hits` is
incremented on the existing entry (recording the new `inputs`/`output_schema`
only when they widen the existing schema) instead of inserting a duplicate.
Below that threshold a new entry is inserted with `hits = 1`.

Retrieval misses (KB_MISS)
--------------------------
When a task's retrieval step fails to resolve a usable entry or playbook for
its `task_type` (empty result set, embedding error, or index unavailable), the
executor logs a `KB_MISS` record carrying `task_type`, `normalized_intent`,
the failure reason, and the task id. `KB_MISS` records are counted per
`task_type` by curation and are the signal that a coverage gap exists; they
are never merged into an entry and are pruned with the rest of the log.

Weekly pruning (kb prune)
-------------------------
`kb prune --stale-days 30` runs on the weekly maintenance schedule and drops
entries that have `hits == 0` and `confidence < 0.8` and have not been touched
in more than `--stale-days` days. Entries with any hits, or with confidence at
or above the promotion threshold, are retained regardless of age. Pruning runs
before the next curation pass so eviction and digest accounting see the
reduced set.

Wiring
------
All of the above is hooked into the task executor's post-hook in
`src/executor/run_task.py`: on `SUCCESS_VALIDATED` it runs `write_back()`; on
retrieval failure it emits the `KB_MISS` record; the weekly job invokes
`kb prune --stale-days 30`.