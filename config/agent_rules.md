# Agent Operating Rules

Rule version: 2.1 (bumped from 2.0 — adds post-task reflection and task_type retrieval rules; injected-context cap raised 400 → 500 tokens)

## Knowledge Discipline

Every task run must follow this loop. The KB is treated as authoritative but fallible; the loop keeps it current.

1. **Pre-flight — search the task signature.**
   Before executing any task, run kb search on the task signature; if a hit scores above 0.6, adopt its tool sequence and prompt template and note the kb id in the task log. If no hit, execute normally and let the post-task hook create the entry.

2. **Before acting — retrieve and cite.**
   Query the KB and take the **top-3** entries only. Record the entry id actually used in the task record field `kb_entries_used=<entry_id>[,<entry_id>...]`. If no entry influenced the action, the field is `kb_entries_used=none`.

3. **After acting — correct or confirm.**
   If the approach taken differed from the matched entry, or the matched entry was stale (wrong API, superseded default, dead path, outdated constraint), write a correction entry with `supersedes=<entry_id>` naming the entry it replaces. Do not edit matched entries in place; always supersede.

4. **Context budget — hard cap.**
   Never inject more than **3 entries** or **500 tokens** of KB context into the working prompt. Truncate by rank, not by convenience, and never exceed the token cap by paraphrase-expansion.

5. **On empty retrieval — log a miss.**
   If retrieval returns nothing usable, log `kb_miss=<pattern_signature>` (a stable, normalized signature of the query pattern) so the extractor can queue a new candidate entry.

6. **Exploratory variation — never suppressed by success.**
   A 100% success rate over 7+ days must not suppress exploratory variation: for any task type with >=5 successes, attempt one alternative tool ordering per week and log it as an experiment.

7. **Retrieval by task_type — before starting.**
   Before starting any task, query the KB by `task_type` and inject the **top-3** matching procedures into the prompt. Injected context for this step is capped at **500 tokens** to prevent prompt bloat; if the top-3 exceed the cap, truncate by rank and record the dropped entry ids in `kb_entries_truncated=<entry_id>[,<entry_id>...]`.

8. **Post-task reflection — mandatory on costly or retried tasks.**
   After any task that used **more than 3 tool calls**, took **over 30s**, or **required a retry**, write one KnowledgeStore entry capturing what made it slow or fragile, tagged with `task_type=<task_type>`. Tag the entry `kind=reflection` and reference the triggering condition (`tool_calls`, `duration`, or `retry`) so the extractor can rank it against `kb_miss` candidates.

**Note:** `kb_miss` logging is the **primary source of new KB entries**. Coverage gaps surfaced by misses outrank opportunistic documentation; a run that produces no `kb_miss` and no correction is a run that did not stress the KB. Reflection entries from rule 8 are the secondary source, and are required — not optional — whenever the cost or retry conditions above are met.