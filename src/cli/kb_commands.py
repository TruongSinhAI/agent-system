#!/usr/bin/env python3
"""`kb` CLI command group: knowledge-base (KB) lifecycle management.

The knowledge base is the durable memory of the agent fleet: every recurring
success, every retrieved pattern, every confidence score lives here.  This
module exposes the operational interface used to keep that store healthy.

Subcommands
-----------
kb stats  [--stale-days 30] [--json]
             Reports the health of the knowledge base:
               * total entry count (live vs. archived),
               * type distribution across entries,
               * a hit_count histogram (how often entries are actually used),
               * stale entries: live entries with no update in the trailing
                 window (default 30d).
kb promote  [--min-hits 5] [--by 0.15] [--cap 0.99] [--dry-run]
             Raises the confidence of repeatedly-used entries (hit_count >=
             --min-hits), capped so no entry becomes un-falsifiable.
kb demote   [--max-age-days 60] [--min-hits 0] [--dry-run]
             Archives entries that are both old (no update in --max-age-days)
             and barely used (hit_count <= --min-hits) into
             ``knowledge/archive/`` so they drop out of retrieval.
kb dedup    [--threshold 0.9] [--dry-run]
             Merges near-duplicate entries (token Jaccard similarity >=
             --threshold), keeping the highest confidence and summing hit
             counts, then deletes the absorbed duplicates.
kb export   [--format json|md] [--out PATH]
             Renders the whole knowledge base as JSON or Markdown for backup,
             review, or promotion across environments.
kb inspect  <id> [--json]
             Prints one entry in full: text, type, confidence, hit_count,
             age, tags, and the near-duplicates that would be merged with it.
kb rollback <snapshot_id> [--dry-run]
             Restores the store from a previously written snapshot.

Every mutating subcommand (promote / demote / dedup / rollback) writes a
timestamped snapshot of the whole store to ``knowledge/.snapshots/`` *before*
touching anything, prints a before/after diff of