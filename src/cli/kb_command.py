#!/usr/bin/env python3
"""kb — operator-facing knowledge-base CLI.

Provides the ``kb`` subcommand group with the following verbs:

  kb ingest [--since 7d] [--dry-run]
                                        batch-extract entries from stored
                                        traces via :class:`SuccessIngestor`.
                                        Every successful task recorded inside
                                        the window (``--since``, default
                                        ``7d``) is replayed and distilled into
                                        a knowledge-base entry carrying a
                                        signature, a strategy, a hit count and
                                        a confidence score.  With ``--dry-run``
                                        the derived entries are only reported,
                                        nothing is written to the index.
  kb query "<text>" [--top-k 5]
                                        BM25 (k1=1.5, b=0.75) retrieval over
                                        the entry index, blended with a
                                        recency weight so that recently hit
                                        entries outrank stale ones.  Each hit
                                        prints its signature, strategy,
                                        hit_count and confidence.
  kb promote <id> --to rules
                                        write a live entry into the active
                                        prompt/rules file as a standing
                                        instruction, so the entry is applied on
                                        every subsequent run rather than only
                                        surfaced by ``kb query``.
  kb stats [--json]                     entry count, the top 10 entries by
                                        hit_count and the stale entries whose
                                        ``last_hit_at`` is older than 30 days.
  kb search <query> [--top-k 10]
                                        keyword + fuzzy match over
                                        ``prompts/patterns.md`` and the stored
                                        episodes, ranked by recurrence count so
                                        the most-repeated pattern wins.
  kb digest [--json]                    prints the top 5 most-reused patterns
                                        and the 3 least-used entries as prune
                                        candidates.
  kb export --format md|json
                                        serialise the whole index (plus the
                                        pattern table) for portability.

The four operator verbs below are the write-side counterpart of the read-side
verbs above and are backed by the BM25 + tag-filter retriever that lives in
:mod:`src.kb.retriever`:

  kb add --task-type X --strategy "..." [--tags a,b] [--dry-run]
                                        append a new entry to the index.  The
                                        entry is seeded with ``times_reused=0``
                                        and ``success_count=0``; tags are
                                        stored as a lower-cased, de-duplicated
                                        list so the retriever can filter on
                                        them exactly.
  kb search --query "..." [--limit 5] [--tags a,b] [--min-reuse N]
                                        retrieve the top-k entries for a free
                                        text query.  Scoring is BM25 over the
                                        query terms plus a reuse-frequency
                                        bonus derived from ``times_reused`` and
                                        ``success_count``; ``--tags`` narrows
                                        the candidate set before scoring and
                                        ``--min-reuse`` drops entries that have
                                        never been applied.
  kb promote <id>
                                        increment ``times_reused`` and
                                        ``success_count`` on the addressed
                                        entry and refresh ``last_reused_at``.
  kb prune --below-reuse 0 --older-than 30d
                                        drop entries whose ``times_reused`` is
                                        below the threshold *and* whose last
                                        reuse is older than the window.

``kb ingest`` is also wired into the nightly cron job, alongside the existing
7-day failure report; see :func:`nightly_cron_lines`.

Every subcommand accepts ``--json`` so the output can be piped into scripts.

Entries live in a single JSON index at ``data/knowledge/index.json`` (override
with ``KB_INDEX_PATH``).  Promoted entries are appended to the active rules
file at ``prompts/rules.md`` (override with ``KB_RULES_FILE``).  ``kb search``
and ``kb digest`` additionally read the pattern table at ``prompts/patterns.md``
(override with ``KB_PATTERNS_FILE``) and the episode store at
``data/episodes`` (override with ``KB_EPISODES_DIR``).

The group is registered by :func:`register_kb` and is wired into the shared
argparse entrypoint by :func:`register_all`, alongside the existing
``ingest``, ``rules``, ``trace`` and ``doctor`` command groups.  Click-based
entrypoints wire the same group in via
``src/cli/main.py:register(kb_command)``.

The retrieval-facing verbs added for the dispatcher integration are:

  kb query "<text>" [--top-k 5]
                                        BM25 (k1=1.5, b=0.75) retrieval over
                                        ``data/knowledge/base.jsonl`` blended
                                        with ``data/knowledge/patterns.jsonl``,
                                        re-ranked by an exponential recency
                                        weight; prints the top 5 with their
                                        combined scores.
  kb promote <id>
                                        manually mark an entry as a proven
                                        pattern: it is copied into the pattern
                                        store with ``proven=True`` so future
                                        retrievals treat it as authoritative.
  kb stats [--json]                     entry count, growth rate per day, the
                                        top 10 most-retrieved patterns and the
                                        stale entries with zero hits in 30 days.
  kb inject --task-type <t> [--top-k 3]
                                        emit a ready-to-paste context block for

The dispatcher-facing ``kb`` group adds four verbs of its own:

  kb search <query> [--k 5]
                                        hybrid retrieval over the knowledge
                                        base: BM25 over the query terms is
                                        fused with a dense embedding cosine
                                        score, and the fused ranking is
                                        printed one line per hit carrying the
                                        rank, the combined score and the
                                        ``task_id`` the entry was mined from,
                                        so an operator can trace any result
                                        back to the originating trace.
                                        ``--k`` controls how many hits are
                                        printed (default 5).
  kb stats [--json]                     reports the total entry count, the
                                        index growth rate per day, the top 10
                                        most-retrieved entries and the stale
                                        entries that have not been hit in over
                                        30 days.
  kb promote <entry_id>
                                        mark a raw telemetry record as a
                                        curated ``lesson``: the record is
                                        lifted out of the raw trace store and
                                        flagged so that it is always injected
                                        into prompts, independent of any
                                        retrieval score.
  kb export --format jsonl
                                        serialise the index as newline-
                                        delimited JSON for backup and
                                        portability; one JSON object per line,
                                        stable ordering, no trailing newline.

The group is registered next to the existing command groups in the shared
argparse entrypoint (:func:`register_all`) and in the Click entrypoint
(``src/cli/main.py:register(kb_command)``).