{
  "version": 2,
  "rows": [
    {
      "id": "reliability",
      "label": "Reliability",
      "order": 4,
      "widgets": [
        "knowledge.growth",
        "cost.latency",
        "unverified.successes",
        "task.patterns"
      ]
    }
  ],
  "widgets": {
    "knowledge.growth": {
      "id": "knowledge.growth",
      "title": "Knowledge Growth",
      "type": "sparkline+stat",
      "row": "reliability",
      "size": { "w": 4, "h": 2 },
      "series": [
        {
          "id": "kb_entries",
          "kind": "sparkline",
          "metric": "kb.entry_count",
          "window": "30d",
          "granularity": "1d",
          "source": "knowledge_base.entries",
          "aggregate": "count",
          "color": "#4C8BF5"
        }
      ],
      "stats": [
        {
          "id": "coverage_pct",
          "label": "Coverage",
          "kind": "percent",
          "formula": "tasks_with_kb_template / tasks_total",
          "numerator": {
            "source": "tasks",
            "filter": "kb_template_id != null",
            "window": "today"
          },
          "denominator": {
            "source": "tasks",
            "window": "today"
          },
          "format": "0.0%",
          "thresholds": { "warn": 0.6, "critical": 0.4 }
        }
      ],
      "empty_state": "No KB entries recorded in the last 30 days."
    },
    "cost.latency": {
      "id": "cost.latency",
      "title": "Cost & Latency by Task Type",
      "type": "dual-axis-line",
      "row": "reliability",
      "size": { "w": 6, "h": 3 },
      "axes": {
        "left": { "id": "latency", "label": "p95 latency (ms)", "unit": "ms" },
        "right": { "id": "cost", "label": "Mean token cost / task", "unit": "tokens" }
      },
      "series": [
        {
          "id": "p95_latency",
          "axis": "latency",
          "metric": "task.latency_ms",
          "aggregate": "p95",
          "group_by": "task_type",
          "color": "#E4685D"
        },
        {
          "id": "mean_token_cost",
          "axis": "cost",
          "metric": "task.token_cost",
          "aggregate": "mean",
          "group_by": "task_type",
          "color": "#F5A623",
          "dash": "4 2"
        }
      ],
      "window": "24h",
      "granularity": "1h",
      "legend": { "position": "bottom", "interactive": true },
      "empty_state": "No task telemetry in the last 24 hours."
    },
    "unverified.successes": {
      "id": "unverified.successes",
      "title": "Unverified Successes",
      "type": "count+list",
      "row": "reliability",
      "size": { "w": 4, "h": 3 },
      "stat": {
        "id": "unverified_count",
        "label": "Flagged (24h)",
        "source": "tasks",
        "filter": "rule == 'silent_failure'",
        "window": "24h",
        "aggregate": "count",
        "format": "0"
      },
      "list": {
        "source": "tasks",
        "filter": "rule == 'silent_failure'",
        "window": "24h",
        "sort": { "field": "flagged_at", "direction": "desc" },
        "limit": 50,
        "columns": [
          { "field": "task_id", "label": "Task" },
          { "field": "task_type", "label": "Type" },
          { "field": "flagged_at", "label": "Flagged", "format": "iso8601" },
          { "field": "reason", "label": "Reason" }
        ],
        "link_to": "/tasks/{task_id}"
      },
      "empty_state": "No tasks flagged by the silent_failure rule in the last 24h."
    },
    "task.patterns": {
      "id": "task.patterns",
      "title": "Recurring Task Patterns",
      "type": "TaskPatternWidget",
      "row": "reliability",
      "size": { "w": 8, "h": 4 },
      "cluster": {
        "source": "tasks",
        "filter": "status == 'completed'",
        "window": "today",
        "keys": ["task_type", "tool_sequence"],
        "normalize": {
          "tool_sequence": {
            "collapse_consecutive_duplicates": true,
            "strip_variables":