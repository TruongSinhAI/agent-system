# Agent Operating Rules

Rule version: 2.0 (bumped from 1.0 — adds §Knowledge Discipline)

## Knowledge Discipline

Every task run must follow this loop. The KB is treated as authoritative but fallible; the loop keeps it current.

1. **Before acting — retrieve and cite.**
   Query the KB and take the **top-3** entries only. Record the entry id actually used in the task record field `kb_entries_used=<entry_id>[,<entry_id>...]`. If no entry influenced the action, the field is `kb_entries_used=none`.

2. **After acting — correct or confirm.**
   If the approach taken differed from the matched entry, or the matched entry was stale (wrong API, superseded default, dead path, outdated constraint), write a correction entry with `supersedes=<entry_id>` naming the entry it replaces. Do not edit matched entries in place; always supersede.

3. **Context budget — hard cap.**
   Never inject more than **3 entries** or **400 tokens** of KB context into the working prompt. Truncate by rank, not by convenience, and never exceed the token cap by paraphrase-expansion.

4. **On empty retrieval — log a miss.**
   If retrieval returns nothing usable, log `kb_miss=<pattern_signature>` (a stable, normalized signature of the query pattern) so the extractor can queue a new candidate entry.

**Note:** `kb_miss` logging is the **primary source of new KB entries**. Coverage gaps surfaced by misses outrank opportunistic documentation; a run that produces no `kb_miss` and no correction is a run that did not stress the KB.