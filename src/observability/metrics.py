Per-task metrics collection, latency percentiles, cost accounting and the
``dashboard`` CLI widget.

Replaces the legacy binary success counter with a :class:`MetricsCollector` that
records, for every task: ``task_signature``, ``duration_ms``, ``token_in``,
``token_out``, ``retry_count``, ``repair_count``, ``tool_calls``,
``tool_errors``, ``tool_calls_by_name``, ``tool_errors_by_name``, ``rule_hit``
and ``cache_hit``.  Every metric is aggregated *per dimension*
(``task_signature``) so that latency, cost, reliability and volume can be
compared across task kinds instead of only in aggregate.

Public surface
--------------
* ``MetricsCollector``  - thread-safe accumulator / query API.  Exposes
  per-task p50/p95 latency, token spend, retry count, tool-call count and
  cache-hit rate (plus success rate and week-over-week deltas).
* ``collector``         - process-wide singleton used by the runtime.
* ``MetricsStore``      - rolling 30-day SQLite table ``metrics_daily``.
* ``dashboard_widget``  - eight-panel dict for the UI widget:
    1. p50/p95 duration per ``task_signature``
    2. token cost per task signature and per day
    3. retry / repair count per task signature
    4. tool error rate by tool name
    5. rule-hit rate (% of tasks served from ``knowledge/rules.yaml``)
    6. task complexity histogram by tool-call count
    7. success rate per task signature
    8. week-over-week deltas for every panel above
* ``metrics_json``      - payload served by the ``/metrics`` JSON endpoint.
* ``python -m cli.metrics dashboard`` - prints the same panels as a rich
  table and appends a JSON line to ``metrics/history.jsonl`` for trend charts.
* ``python -m cli.metrics stats``     - the ``kb stats`` command: one-shot
  per-task summary (p50/p95, tokens, retries, tool calls, cache-hit rate).
* ``python -m cli.metrics serve``     - exposes ``metrics_json`` at ``/metrics``.
* ``python -m cli.metrics report --days 30`` - legacy alias of ``dashboard``.

Trends survive restarts