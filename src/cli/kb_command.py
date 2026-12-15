```python
#!/usr/bin/env python3
"""kb — operator-facing knowledge-base CLI.

Provides the ``kb`` subcommand group:

  kb add <text> [--tags a,b] [--source-task-id ID] [--type TASK_TYPE]
                                        append a new entry to the KB (auto-deduped
                                        against near-identical existing entries)
  kb list [--tag X] [--since 7d] [--status S]
         [--sort seen_count|last_used|success_rate] [--limit N]
                                        enumerate entries (optionally filtered by
                                        tag / recency window / lifecycle status)
                                        ordered by reuse, recency or hit rate
  kb search <query> [--type task_type] [--top-k N] [--tag X] [--since 7d]
                                        ranked semantic retrieval over the KB
                                        (embedding similarity search backed by a
                                        SQLite FTS5 index, so results are ranked
                                        both semantically and lexically;
                                        tf-idf cosine + BM25 + tag/title/recency
                                        boosts)
  kb show <entry_id>                    print the full entry plus every task_id
                                        that contributed to it
  kb promote <entry_id> [--as rule]     mark a high-reuse entry as a canonical
                                        template and retire its duplicates
  kb promote <entry_id> --to rules      elevate a high-confidence entry into the
                                        system prompt/rules as a hard constraint
  kb prune [--older-than 90d] [--stale-days 90] [--max-seen 0]
                                        drop stale or never-reused entries
  kb dedupe [--threshold 0.92] [--apply]
                                        merge near-duplicate entries whose cosine
                                        similarity exceeds the threshold
  kb stats                              summary counters: entries, tags, status
                                        mix, reuse/hit-rate totals, top entries
  kb export --format md [--out PATH]    render the KB as a human-readable playbook

Entries live in a single JSON index at ``data/knowledge/index.json`` (override
with ``KB_INDEX_PATH``).  Alongside it a SQLite FTS5 index is maintained at
``data/knowledge/fts.db`` (override with ``KB_FTS_PATH``) so that ``kb search``
can combine dense embedding similarity with lexical BM25 matching, and ``kb
list``/``kb prune`` can filter without loading the