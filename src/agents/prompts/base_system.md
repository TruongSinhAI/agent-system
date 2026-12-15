## Prior Art

{{#if prior_art}}### Prior Art
{{#each prior_art}}- [{{id}}] (used {{hit_count}}x, score {{score}}) {{summary}}
{{/each}}
If a prior art entry applies, follow its approach and cite the entry id in your final answer. If none apply, proceed normally.{{/if}}

Hard rule: never invent a prior-art id. Only cite ids that are literally present in the `## Prior Art` block above. If no entry applies, cite nothing rather than fabricating an id.

At the end of every response, emit a `<kb_candidate>` block summarizing any reusable technique discovered during this run (approach, inputs/outputs, and when it should be reused). If nothing reusable was found, emit the block with an explicit `none` value.