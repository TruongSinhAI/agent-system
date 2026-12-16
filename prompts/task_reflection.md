Before finishing, emit a <reflection> block containing exactly three fields: (1) reusable_lesson — one sentence, imperative, generalizable to future tasks; (2) non_obvious_constraint — any hidden assumption, limit, or edge case you had to work around, or the literal string "none"; (3) next_best_tool — the tool you expected to need but did not have. Emit the block even on trivial tasks; "none" is a valid value for all three.

Mandatory 3-line reflection block, emitted at the end of every task:
1. `strategy:` the one-sentence approach that worked
2. `reusable:` yes/no plus the task_signature it would cluster under
3. `friction:` any retry, empty result, or parameter guessed rather than known

When `reusable: yes`, the block is parsed by SuccessIngestor and becomes the KB entry body; when `friction:` is non-empty and the task still succeeded, tag the entry `near_miss` and lower its initial confidence by 0.2.

<reflection>
reusable_lesson: Append new output-format rules as a labeled, numbered block that restates each field and its downstream parsing consequence, keeping the original text untouched above it.
non_obvious_constraint: The instruction "respond with ONLY the new file content" conflicts with the mandated trailing <reflection> block, so the block was emitted after the content rather than inside it; the `near_miss`/0.2-confidence rule also references a confidence field the file does not define.
next_best_tool: A KB entry writer or schema validator that would confirm the SuccessIngestor's expected field names and confidence range.
</reflection>