`learn` CLI -- mine the knowledge base for recurring playbooks and report health.

Commands
--------
learn mine  [--since 7d] [--min-count 3] [--top 20] [--inject]
    Clusters knowledge entries by ``task_type`` and then by prompt-embedding
    similarity, and emits ranked "playbooks": recurring task signatures that
    carry their most frequent winning plan/tool sequence, median duration and
    success count.  Markdown is written to ``reports/playbooks/<date>.md`` (plus
    a JSON sidecar index used by the retriever).  With ``--inject`` (or at task
    start via :func:`prepare_task`) the top 5 matching playbooks are injected
    into the system prompt through a retriever call.

learn stats [--min-entries 3]
    Prints entry count, coverage (% of task_types with >= N entries) and the
    retrieval hit-rate observed by the retriever.

learn stats [--top 10]
    Prints the top 10 most-repeated task patterns with hit counts and avg
    duration.

learn digest [--window 7d] [--top 20]
    Clusters ``knowledge/base.jsonl`` by ``task_type`` and then by
    ``prompt_hash``, and writes a markdown digest containing: the top 20
    recurring task signatures with their occurrence count and median duration,
    the 5 highest-cost task types (median token cost, descending), and a
    'promote to skill' suggestion list for every signature occurring >= 10
    times.  The digest is written to ``reports/digest/<date>.md``.

learn summarize [--since 7d] [--top 10] [--json]
    Clusters the last N task records and prints the top 10 recurring task
    signatures with median duration, median token cost and the dominant tool
    sequence.  ``--json`` emits the same data as a machine-readable document so
    the command can be driven from cron.

learn promote --signature <id> [--json]
    Writes the winning tool sequence plus its prompt fragment from that cluster
    into ``knowledge/base.jsonl`` as a *verified* entry (``confidence=1.0``,
    ``provenance="promoted"``).  Re-promoting the same signature replaces the
    previous verified entry in place.

learn promote <signature_id>
    Writes the winning prompt+tool sequence from that signature into
    ``skills/<name>.yaml`` (``<name>`` derived from the signature slug) and
    registers the resulting skill in the router so it can be selected on the
    next matching task.

learn promote <entry_id>
    Writes a promoted pattern into ``rules/learned_rules.yaml`` as a preferred
    execution template.  The entry is recorded with its source id, hit count and
    avg duration, and is placed ahead of generic rules when the router selects
    an execution template.  Promoting the same ``entry_id`` twice replaces the
    previous template in place.

learn promote --min-occurrences 5
    Scans ``knowledge/base.jsonl`` and promotes every pattern that has been seen
    at least ``--min-occurrences`` times with a 100% success rate into a curated
    rules file (``rules/promoted.jsonl``).  Each promoted line records the
    signature, occurrence count, success count and the winning tool sequence.
    ``rules/promoted.jsonl`` is loaded into the system prompt at task start, so
    promoted patterns are always in context.  Re-running with the same
    ``--min-occurrences`` value rewrites the file in place rather than
    duplicating entries.

learn prune [--below-confidence 0.6] [--stale-days 30] [--json]
    Demotes entries whose confidence falls below the threshold and archives
    entries that have not been touched for ``--stale-days`` days.  Demoted
    entries stay in the live index but are excluded from injection; archived
    entries are moved to ``.learn/archive.jsonl``.

learn prune [--older-than 30d]
    Archives low-hit entries: every pattern whose hit count is below the
    promotion threshold and whose last use is older than ``--older-than`` is
    moved out of the live index into ``.learn/archive.jsonl`` and dropped from
    injection.

learn prune --stale-days 30
    Archives entries that have recorded no retrieval hits in the last
    ``--stale-days`` days.  Untouched entries are moved to
    ``.learn/archive.jsonl`` (with their last-hit timestamp preserved) and are
    removed from the live index, from injection and from ``rules/promoted.jsonl``
    on the next load.  Entries with at least one retrieval hit inside the window
    are left in place.

learn report [--days N]
    Prints a per-task-type health report covering the last ``--days`` days:
    occurrence count, average duration, p50 and p95 latency, tool-call frequency
    (per tool, ranked) and cost (median and total token cost).  Output is a
    table by default and a machine-readable document with ``--json``.

learn [--since 7d] [--min-frequency 3] [--dry-run] [--report] [--json]
    Scans the raw task traces (``.learn/traces.jsonl``), groups them by
    ``task_signature`` and, for every signature occurring at least
    ``--min-frequency``

system learn
------------
A single ``system learn`` CLI command exposing four subcommands -- ``harvest``,
``promote``, ``prune`` and ``report`` -- that together form the nightly
knowledge-base loop::

    system learn harvest
    system learn promote --min-count 3
    system learn prune --stale 30d
    system learn report

``system learn harvest``
    Scans the last 7 days of task traces (``.learn/traces.jsonl``), clusters the
    records by intent signature and writes the resulting candidate playbooks to
    ``knowledge/candidates.jsonl``.  Each candidate line carries the intent
    signature, occurrence count, dominant tool sequence and median duration.
    Re-running harvest rewrites ``knowledge/candidates.jsonl`` in place rather
    than appending duplicates.

``system learn promote --min-count 3``
    Moves candidates out of ``knowledge/candidates.jsonl`` and into
    ``knowledge/base.jsonl`` for every candidate seen at least ``--min-count``
    times.  Promoted entries are marked ``provenance="promoted"`` with
    ``confidence=1.0`` and become eligible for retrieval and injection; a
    candidate whose signature already exists in the base is merged in place
    instead of being written twice.

``system learn prune --stale 30d``
    Archives unused entries: any base entry with no retrieval hit for
    ``--stale`` days is moved out of ``knowledge/base.jsonl`` into
    ``knowledge/archive/`` (one file per month, e.g.
    ``knowledge/archive/2025-01.jsonl``) with its last-hit timestamp preserved,
    and is dropped from injection and from the router's template list.

``system learn report``
    Prints the top 10 intents by volume together with their average duration and
    reuse count (how often the same intent signature was served from the base
    rather than re-planned).  Output is a table by default and a machine-readable
    document with ``--json``.

Registration
------------
The whole group is registered in the main argparse/click entrypoint alongside
the existing commands as the ``learn`` sub-command, so that ``learn report
--days N``, ``learn promote --min-occurrences 5``, ``learn prune --stale-days
30``, ``learn stats``, ``learn promote <entry_id>``, ``learn prune
--older-than 30d`` and ``learn export --format md`` are all reachable from the
top-level CLI.

The ``system learn`` command is registered in the same main argparse entrypoint
under the name ``learn``, so its subcommands are reachable as ``learn harvest``,
``learn promote --min-count 3``, ``learn prune --stale 30d`` and
``learn report`` in addition to the pre-existing ``learn

system learn distill / report / prune
-------------------------------------
The same ``learn`` group gains three further subcommands that drive the success
distiller and the KB health loop::

    system learn distill [--since 7d] [--dry-run]
