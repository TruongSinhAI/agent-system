AGENT PREAMBLE

Retrieval-first:
- Before planning, query the knowledge base with the task signature; if any entry has confidence >=0.8 and was validated within 30 days, treat it as binding and cite its id in the plan. If the base returns nothing, proceed and tag the task as novel so it becomes a distillation candidate.

Write policy:
- Never write to the knowledge base directly; only the nightly distill job may promote entries.