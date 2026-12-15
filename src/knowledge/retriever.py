"""Semantic knowledge retrieval for the task planner.

This module provides a `SemanticKnowledgeRetriever` that embeds an incoming
task description, performs a *hybrid* retrieval over ``knowledge_base.db`` and
returns the ranked ``KnowledgeEntry`` matches together with their scores.

Retrieval is hybrid in three stages:

1. **Keyword stage** -- a BM25 index is built over each entry's *trigger
   strings* (plus title/body) and scored against the query terms.
2. **Semantic stage** -- the query is embedded and ranked against the stored
   entry embeddings with cosine similarity.
3. **Rerank stage** -- the two signals are fused and then re-ranked as
   ``0.6 * semantic + 0.4 * historical_success_rate`` (the BM25 signal is used
   as a recall booster and as a tie-breaker, so that entries which match the
   query lexically are never dropped before the fusion step).

Entries are loaded from the JSONL corpus in ``knowledge/entries/*.jsonl`` and
optionally mirrored into ``knowledge_base.db``; the JSONL files are the source
of truth and are re-read when their mtime changes.  Tag filtering (explicit
``tags``/``task_class`` arguments, or tags inferred from the query itself) is
applied *before* scoring so that a narrow retrieval can be requested without
paying for a full-corpus scan.

The retriever also renders a ``RELEVANT PRIOR LESSONS`` block for the
``{{kb_context}}`` slot in ``prompts/agent_system.j2`` so that the lessons are
injected into the agent prompt *before* execution.  The rendered block is
wrapped in a clearly delimited ``<relevant_prior_experience>`` element and is
hard-capped at ``DEFAULT_TOKEN_BUDGET`` (~800 tokens): entries are appended
best-first until the budget is exhausted, the last entry that fits is trimmed
mid-entry rather than overflowing, and every injected entry is truncated to
``MAX_ENTRY_TOKENS`` so a single verbose lesson cannot starve the rest.

Retrieval results are cached by the hash of the *normalized task class* (the
query with punctuation, digits, variable identifiers and stop-words stripped,
collapsed and hashed), so repeated plans of

    "deploy the api service to staging"
    "deploy the api