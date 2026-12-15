"""Nightly knowledge-base curation and automatic post-task capture.

CLI
---
    system kb curate [--now ISO8601] [--dry-run] [--force-digest]
    system kb curate --capture --task-type TASK_TYPE --intent "how do I rotate a staging DB credential" \
                    [--tools "tool1,tool2"] [--latency-ms N] [--token-cost N] [--retry-count N] \
                    [--inputs-schema FILE] [--output-schema FILE] [--prompt-hash HEX]
    system kb curate --inject --task "how do I rotate a staging DB credential"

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