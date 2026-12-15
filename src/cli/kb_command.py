#!/usr/bin/env python3
"""kb — operator-facing knowledge-base CLI.

Provides the ``kb`` subcommand group with seven actions:

  kb ingest <path> [--kind K] [--tag a,b] [--source-task-id ID]
         [--dry-run] [--json]
                                        bulk-import markdown or JSON logs into the
                                        knowledge base.  Markdown is split on
                                        ``#``/``##`` headings into episodes; JSON
                                        accepts a list of records or a JSONL
                                        stream.  Near-identical episodes are
                                        merged instead of duplicated.
  kb list [--tag X] [--kind K] [--min-confidence 0.5] [--limit 50] [--json]
                                        enumerate live entries newest-first with
                                        id, kind, confidence, reuse count and
                                        title; the default browse surface.
  kb show <id> [--json]                 dump one entry in full — body, tags,
                                        provenance, retrieval history and the
                                        FTS row that backs it.
  kb search <query> [--top-k 5] [--tag X] [--kind K] [--since 7d] [--json]
                                        semantic + tag-filtered retrieval.
                                        Ranks by embedding cosine similarity
                                        fused with a SQLite FTS5 BM25 pass, and
                                        prints ``id / score / snippet`` per hit.
  kb promote <task_id> [--tag X] [--kind K] [--json]
                                        lift the episodes produced by a finished
                                        task into the durable KB and bump their
                                        confidence, so good runs feed retrieval.
  kb prune [--stale-days 30] [--older-than 90d] [--min-score 0.1]
         [--dry-run] [--json]
                                        archive low-reuse entries older than the
                                        window into ``data/knowledge/archive.json``
                                        and drop them from the live index.
  kb stats [--json]                     entries by kind, by tag, by age bucket,
                                        the top-10 most-retrieved episodes, and
                                        the retrieval hit-rate — the KB's visible
                                        health metric alongside task success rate.

Every subcommand accepts ``--json`` so the output can be piped into scripts.

Entries live in a single JSON index at ``data/knowledge/index.json`` (override
with ``KB_INDEX_PATH``).  Alongside it

``kb`` also exposes a small authoring and delivery surface that sits on top of
the same index:

  kb add <text> [--tags a,b] [--kind K] [--json]
                                        write