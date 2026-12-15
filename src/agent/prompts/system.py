{% if kb.count > 0 %}
## Relevant prior runs
{% for hit in kb.retrieve(query=task_description, k=5) %}
- [score {{ hit.score }}, used {{ hit.uses }}x, avg {{ hit.avg_duration }}] {{ hit.task_signature }} -> {{ hit.tool_sequence }} -> {{ hit.output_hash }}
{% endfor %}
If a prior run above has score >= 0.85, reuse its tool-call sequence unless the input differs materially; otherwise plan from scratch.
{% endif %}