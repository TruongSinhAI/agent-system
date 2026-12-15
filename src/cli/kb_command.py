#!/usr/bin/env python3
"""kb — operator-facing knowledge-base CLI.

Provides the ``kb`` subcommand group with six verbs:

  kb search <query> [--limit 5] [--tag T] [--kind K] [--task-type T]
                    [--no-embed] [--json]
                                        BM25 over entry text, optionally
                                        blended with an embedding score
                                        (reciprocal-rank fusion); returns the
                                        top N with signature, reuse_count and
                                        last_used.  ``--task-type ""`` plus an
                                        empty query yields the top-3 entries
                                        applicable to the current task type.
  kb stats [--json]                     entries, hit rate per entry,
                                        last-used timestamp, top-20 signatures
                                        by reuse, average duration by category
                                        and stale entries (>30d untouched).
  kb distill [--since 7d] [--min-occurrences 5] [--json]
                                        run the distiller on demand: cluster
                                        recent entries by signature and emit
                                        merge candidates for signatures seen at
                                        least ``--min-occurrences`` times.
  kb promote <id> [--json]              manually mark an entry (or a
                                        ``cand-…`` distill candidate) as
                                        canonical/preferred so retrieval and
                                        the daily summary prefer it.
  kb retire <entry_id> [--json]         manually retire an entry: archive it
                                        with ``status=retired`` and drop it
                                        from the live index.
  kb prune [--stale-days 30] [--min-reuse 1] [--dry-run] [--json]
                                        archive low-reuse entries to
                                        ``knowledge/archive.jsonl`` and drop
                                        them from the live index.

Every subcommand accepts ``--json`` so the output can be piped into scripts.

Entries live in a single JSON index at ``data/knowledge/index.json`` (override
with ``KB_INDEX_PATH``).  Archived entries are appended, one JSON object per
line, to ``data/knowledge/archive.jsonl``.

``kb stats`` is also the single source of truth for the reuse curve: the daily
summary imports :func:`stats_payload` / :func:`daily_summary_lines` so the
operator sees reuse, not just task count.

The group is registered from the top-level CLI entrypoint alongside the other
command groups by :func:`register`, which attaches :func:`build_parser`'s
``kb`` subparser to any argparse root (or the equivalent click group).
"""

from __future__ import