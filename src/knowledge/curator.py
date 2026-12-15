Nightly knowledge-base curation and automatic post-task capture.

CLI
---
    system kb curate [--now ISO8601] [--dry-run] [--force-digest]
    system kb curate --capture --task-type TASK_TYPE --intent "how do I rotate a staging DB credential" \
                    [--tools "tool1,tool2"] [--latency-ms N] [--token-cost N] [--retry-count N] \
                    [--inputs-schema FILE] [--output-schema FILE] [--prompt-hash HEX]
    system kb curate --inject --task "how do I rotate a staging DB credential"
    system kb curate --week [--now ISO8601] [--dry-run] [--out knowledge/curated.md]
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

Weekly curator (kb curate --week)
---------------------------------
`system kb curate --week` is the human-facing weekly review pass, run once per
week from cron (see Wiring). It is stricter than the idle-hook pipeline and
produces a reviewable artifact:

1. cluster    group every KB entry by `task_signature` (the canonical
              task-type signature, not the intent embedding), so the curated
              set is organized by what the task *is* rather than by how it was
              phrased.
2. promote    an entry is promoted into the curated set when
              `success_count >= 5` and `failure_count == 0`. A single failure
              disqualifies an entry regardless of how many successes it has;
              promotion is per-entry, and the whole `task_signature` group is
              emitted when any of its members qualifies.
3. demote     entries with no use for 30 days (`now - last_used > 30d`,
              WEEKLY_DEMOTE_DAYS) are moved to the archive index. Demotion is
              reversible: an archive entry re-promoted by a later success is
              restored to the active set.
4. write      the promoted entries are rendered to `knowledge/curated.md`
              (`--out` overrides the path), human-readable and grouped by task
              type, each group headed by the task type and each entry listing
              its winning strategy, success/failure counts, and last-used date.
              The file is rewritten wholesale each run, so it is always a
              snapshot of the current curated set rather than an accumulator.
5. report     the run prints a diff of the pass: promoted entries (with the
              signature group they joined), demoted entries, and the counts of
              each. With `--dry-run` the diff is printed and neither
              `knowledge/curated.md` nor the archive index is touched.

`--week` is orthogonal to `--capture` and `--inject`; it reads the KB as it
stands and never drains pending lessons.

Weekly rollup health (kb_health)
--------------------------------
The daily rollup carries a `kb_health` block so the KB's state is visible
alongside the other daily metrics:

    kb_health:
      entries:        <count of live KB entries>
      promoted:       <count of entries in the curated set>
      archived:       <count of entries in the archive index>
      avg_confidence: <mean confidence across live entries>

`entries`, `promoted`, and `archived` are read from the KB and curated indices
at rollup time; `avg_confidence` is the arithmetic mean of `confidence` over
live entries (0.0 when the KB is empty). The weekly curator run updates
`promoted` and `archived` as a side effect of its pass, so the first rollup
after a weekly run reflects the new counts.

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

The weekly curator is wired from cron alongside pruning:

    # weekly KB maintenance, Sunday 03:00 local
    0 3 * * 0  system kb curate --week --out knowledge/curated.md >> var/log/kb-week.log 2>&1
    30 3 * * 0 system kb prune --stale-days 30            >> var/log/kb-week.log 2>&1

Pruning is scheduled after the curator so the weekly diff reports demotions
before they are deleted. The `kb_health` block is emitted by the daily rollup
job in `src/rollup/daily.py`.