#!/usr/bin/env python3
"""kb — operator-facing knowledge-base CLI.

Provides the ``kb`` subcommand group with the following verbs:

  kb add <kind> <key> <value> [--tag T] [--steps-json <file>] [--json]
                                        append a hand-written entry of the
                                        given ``kind`` (``procedure``,
                                        ``diagnostic``, ``heuristic``, …).
                                        ``<key>`` is the trigger key an
                                        operator would type and ``<value>`` is
                                        the body of the entry.  ``--steps-json``
                                        points at a JSON file holding the
                                        ordered step list (a list, or an object
                                        with a ``steps`` key).
  kb search "<query>" [--k 5] [--min-confidence 0.6] [--kind K] [--json]
                                        token-overlap scoring over the entry
                                        text blended with an exact trigger-hash
                                        match; prints the matched steps so an
                                        operator can eyeball quality before the
                                        entry is trusted.
  kb top [--by hits|score] [--limit 20] [--json]
                                        highest-value live entries; always
                                        prints a one-line summary (total
                                        entries, top 3 by hits).
  kb list [--kind procedure] [--sort hits|recent|alpha] [--limit 20] [--json]
                                        tabular dump of live entries with kind,
                                        hit count, confidence and age.
  kb stats [--json]                     entry count, kind distribution, top-10
                                        entries by hits, average hits per entry
                                        and the count of stale entries unused
                                        for more than 30 days.
  kb prune [--older-than 90d] [--min-hits 1] [--dry-run] [--json]
                                        archive low-value entries to
                                        ``kb_archive/`` and drop them from the
                                        live index.
  kb export [--format json|md] [--out PATH]
                                        write the knowledge base as JSON or as
                                        a human-readable ``KNOWLEDGE.md``.

Every subcommand accepts ``--json`` so the output can be piped into scripts.

Entries live in a single JSON index at ``data/knowledge/index.json`` (override
with ``KB_INDEX_PATH``).  Archived entries are written to ``kb_archive/`` as
``kb_archive/<