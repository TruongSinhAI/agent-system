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
                                        write one ad-hoc entry straight from the
                                        command line — the fast path for
                                        "remember this" without going through a
                                        file or a finished task.  Tags default to
                                        ``[ad-hoc]``; the entry is embedded and
                                        indexed in the same pass, so it is
                                        immediately retrievable.
  kb search <query> [--top-k 5] [--tag X] [--kind K] [--since 7d] [--json]
                                        as above, but ``--top-k`` is the knob
                                        ``kb inject`` reuses to size its prompt
                                        block.
  kb prune [--stale-days 90] [--json]   default window is 90 days: entries with
                                        zero reuse and no retrieval in the last
                                        ``--stale-days`` are archived rather than
                                        deleted, so the live index stays small
                                        without losing history.
  kb export [--format json] [--tag X] [--kind K] [--out PATH]
                                        serialise the live index (or a filtered
                                        slice of it) for backup or hand-off to
                                        another node.  ``json`` is the only
                                        format today; ``--out`` writes to a file
                                        instead of stdout.
  kb inject --task-type <t> --top-k 5 [--json]
                                        retrieval at execution time.  Resolves
                                        the top ``--top-k`` entries for the given
                                        task type and prepends them to that task's
                                        system prompt as a ``## Retrieved
                                        knowledge`` block, each line prefixed with
                                        its entry id.

``kb inject`` is wired into the task dispatcher: before a task is handed to its
executor, the dispatcher calls it with the task's type, splices the returned
block into the head of the system prompt, and appends one record per injected
entry to ``data/knowledge/injections.jsonl`` (task id, entry id, score, rank).
Those records are what ``kb stats`` counts as reuse, so an entry that is
repeatedly injected scores higher and survives ``kb prune``, while one that is
never retrieved drifts into the archive.