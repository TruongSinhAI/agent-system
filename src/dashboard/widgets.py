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
        "task.patterns",
        "success.efficiency",
        "knowledge.coverage",
        "kb.top_reused",
        "success_rate.sparkline",
        "latency.percentiles",
        "near_miss.trend",
        "kb.growth"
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
    "success.efficiency": {
      "id": "success.efficiency",
      "title": "Success vs. Efficiency",
      "type": "dual-axis-sparkline",
      "row": "reliability",
      "size": { "w": 6, "h": 2 },
      "axes": {
        "left": { "id": "success_rate", "label": "Success rate", "unit": "ratio" },
        "right": { "id": "efficiency", "label": "Tokens / successful task", "unit": "tokens" }
      },
      "series": [
        {
          "id": "success_rate",
          "axis": "success_rate",
          "kind": "sparkline",
          "metric": "task.success",
          "aggregate": "mean",
          "window": "30d",
          "granularity": "1d",
          "color": "#3CB371"
        },
        {
          "id": "tokens_per_success",
          "axis": "efficiency",
          "kind": "sparkline",
          "metric": "task.token_cost",
          "aggregate": "mean",
          "filter": "task.success == true",
          "window": "30d",
          "granularity": "1d",
          "color": "#9B7BEA"
        }
      ],
      "empty_state": "No completed tasks in the last 30 days."
    },
    "success_rate.sparkline": {
      "id": "success_rate.sparkline",
      "title": "Success Rate (30d)",
      "component": "SuccessRateSparkline",
      "type": "sparkline+threshold",
      "row": "reliability",
      "size": { "w": 6, "h": 2 },
      "series": [
        {
          "id": "daily_success_rate",
          "kind": "sparkline",
          "metric": "task.success",
          "aggregate": "mean",
          "window": "30d",
          "granularity": "1d",
          "source": "tasks",
          "value_domain": [0, 1],
          "format": "0.0%",
          "color": "#3CB371"
        }
      ],
      "thresholds": [
        {
          "id": "slo_99",
          "label": "SLO 99%",
          "value": 0.99,
          "kind": "reference-line