#!/usr/bin/env python3
"""`kb` CLI command group: knowledge-base (KB) lifecycle management.

The knowledge base is the durable memory of the agent fleet: every recurring
success, every retrieved pattern, every confidence score lives here.  This
module exposes the operational interface used to search, grow, measure, and
retire that store.

Subcommands
-----------
kb search "<query>" [-k N] [--min-score 0.0] [--json]
             Semantic search over the store.  Text is embedded with a
             deterministic TF-IDF bag-of-words model (no network calls, no
             external model downloads), scored by cosine similarity, and the
             top-k results are printed with their score, id, and the solution
             trace that produced them.
kb ingest <file.md|.json|.jsonl> [--dry-run] [--dedupe-threshold 0.9] [--json]
             Bulk-import entries.  Markdown is split on headings / horizontal
             rules, JSON may be a single object or an array, and JSONL is one
             object per line.  ``--dry-run`` reports what would be written
             without touching the store; ``--dedupe-threshold`` skips any
             candidate whose token Jaccard similarity to an already-known entry
             is at or above the threshold.
kb stats [--dead-days 90] [--growth-days 30] [--json]
             Reports entry count, growth over the trailing window (default
             30d), the top 10 most-hit entries, and dead entries
             (hit_count == 0, untouched for --dead-days, default 90).
kb prune [--dead-than 90] [--dry-run] [--json]
             Archives dead entries (hit_count == 0 and untouched for
             --dead-than days) into ``knowledge/archive/`` so they drop out of
             retrieval.

Registration
------------
The group is registered in ``src/cli/main.py`` as a top-level command,
alongside the existing groups::

    from src.cli.kb import kb

    cli.add_command(kb)

Every mutating subcommand (ingest / prune) writes a timestamped snapshot of
the whole store to ``knowledge/.snapshots/`` *before* touching anything and
prints a before/after diff (added / archived counts) so the change is always
reversible