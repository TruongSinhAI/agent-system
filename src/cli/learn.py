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

learn prune [--below-confidence 0.6] [--stale-days 30] [--json]
    Demotes entries whose confidence falls below the threshold and archives
    entries that have not been touched for ``--stale-days`` days.  Demoted
    entries stay in the live index but are excluded from injection; archived
    entries are moved to ``.learn/archive.jsonl``.

learn [--since 7d] [--min-frequency 3] [--dry-run] [--report] [--json]
    Scans the raw task traces (``.learn/traces.jsonl``), groups them by
    ``task_signature`` and, for every signature occurring at least
    ``--min-frequency``