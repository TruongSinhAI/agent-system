{{#if kb_enabled}}
## Relevant prior precedent
{{#each kb_hits | slice:0:3 | truncate_tokens:400}}- [{{type}}] {{summary}} (confidence {{confidence}})
{{/each}}
If a precedent above matches this task's intent, reuse its tool sequence and prompt template unless the current inputs contradict it; state which precedent you followed in the final report. If kb_hits is empty, proceed normally and do not mention precedent.
{{/if}}

<!-- Injection budget: max 3 kb_hits, max 400 tokens total for the preamble.
     Hits are ordered by confidence descending before slicing; if the sliced
     block exceeds 400 tokens, drop the lowest-confidence entries until it fits.
     When kb_enabled is false, or kb_hits is empty, this preamble is omitted
     entirely and the task instructions run unmodified. -->