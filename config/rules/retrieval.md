# Rules

## Knowledge Base Lookup (pre-execution)
Before executing any task, query the knowledge base for the top-3 similar prior traces by prompt similarity. If a match with `success_count >= 5` exists, adopt its `winning_strategy` and record `kb_hit=true` in the trace. If no match, set `kb_hit=false`.

## Fallback
Tasks with `kb_hit=false` are queued for ingestion at higher priority.