```yaml
# config/task_taxonomy.yaml
# Task type taxonomy.
#
# The seed set below was generated from the last 30 days of task records
# (see `python -m src.task_taxonomy seed --days 30`).  It is intentionally
# small and reviewable: every entry must carry a human-written description,
# a keyword list, and at least one exemplar drawn from real task records so
# that the embedding matcher has something to anchor on.
#
# Matching rules live under `matching:` and are read by
# `src.task_taxonomy.TaskTaxonomy.classify()`.  Anything that falls below
# `matching.threshold` is labelled `uncategorized` and appended to the
# unmatched log for manual taxonomy review.

version: 1
seed_window_days: 30
seeded_at: "2024-06-01"
seed_source: "task_records where created_at >= now() - 30d"

embedding:
  model: "sentence-transformers/all-MiniLM-L6-v2"
  # Type definitions are embedded once at load time and cached on disk.
  cache_path: ".cache/task_type_embeddings.npz"

matching:
  keyword_weight: 0.4
  embedding_weight: 0.6
  # Minimum blended score required before a type is assigned.
  threshold: 0.42
  # Margin over the runner-up type; small margins are treated as ambiguous.
  ambiguity_margin: 0.08
  unmatched_log: "logs/unmatched_tasks.jsonl"
  unmatched_sample_limit: 50

# Types with zero `kb_entries` but high execution volume are surfaced by the
# `kb_coverage` dashboard widget.  `knowledge_bearing` marks the types for
# which a knowledge base entry is expected to exist.
task_types:
  - id: bug_fix
    label: "Bug fix"
    description: >
      Correcting incorrect or unexpected behaviour in existing code,
      including regressions, crashes, off-by-one errors and defect triage.
    keywords:
      - bug
      - fix
      - defect
      - regression
      - crash
      - traceback
      - exception
      - null pointer
      - reproduce
      - root