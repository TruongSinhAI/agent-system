{
  "version": 2,
  "rows": [
    {
      "id": "reliability",
      "label": "Reliability",
      "order": 4,
      "widgets": [
        "knowledge.growth",
        "knowledge.growth.capture",
        "cost.latency",
        "unverified.successes",
        "task.patterns",
        "success.efficiency",
        "knowledge.coverage",
        "kb.top_reused",
        "success_rate.sparkline",
        "latency.percentiles",
        "near_miss.trend",
        "kb.growth",
        "throughput.trend",
        "pattern.reuse",
        "soft_success.rate",
        "success.quality",
        "uncovered.task_types",
        "throughput.latency",
        "cost.per_task"
      ]
    },
    {
      "id": "learning",
      "label": "Learning",
      "order": 5,
      "widgets": [
        "throughput.trend",
        "knowledge.growth.weekly",
        "cost.latency.p95",
        "playbook.coverage",
        "learning.curve"
      ]
    }
  ],
  "widgets": {
    "learning.curve": {
      "id": "learning.curve",
      "title": "Learning Curve",
      "type": "stacked-panels",
      "row": "learning",
      "size": { "w": 8, "h": 6 },
      "layout": { "orientation": "vertical", "panels": ["volume_vs_kb", "top_patterns", "near_miss_list"] },
      "panels": [
        {
          "id": "volume_vs_kb",
          "title": "Daily Task Volume vs Knowledge Entries",
          "kind": "sparkline",
          "series": [
            {
              "id": "tasks_daily",
              "label": "Tasks",
              "metric": "tasks.created",
              "window": "30d",
              "granularity": "1d",
              "source": "tasks",
              "aggregate": "count",
              "color": "#4C8BF5"
            },
            {
              "id": "kb_entries_daily",
              "label": "KB Entries",
              "metric": "kb.entry_count",
              "window": "30d",
              "granularity": "1d",
              "source": "knowledge_base.entries",
              "aggregate": "count",
              "color": "#34C38F"
            }
          ],
          "overlay": "dual-axis",
          "empty_state": "No task or KB activity recorded in the last 30 days."
        },
        {
          "id": "top_patterns",
          "title": "Top 5 Recurring Task Patterns",
          "kind": "table",
          "source": "task.patterns",
          "columns": [
            { "id": "pattern", "label": "Pattern", "field": "pattern_id", "kind": "text" },
            { "id": "occurrences", "label": "Occurrences", "field": "occurrence_count", "kind": "integer", "format": "0" },
            { "id": "avg_latency", "label": "Avg Latency", "field": "latency_ms", "kind": "duration", "aggregate": "avg", "format": "0 ms" },
            { "id": "avg_quality", "label": "Avg Quality", "field": "quality_score", "kind": "number", "aggregate": "avg", "format": "0.00" }
          ],
          "sort": [{ "field": "occurrence_count", "direction": "desc" }],
          "limit": 5,
          "window": "30d",
          "empty_state": "No recurring task patterns detected."
        },
        {
          "id": "near_miss_list",
          "title": "Near Misses",
          "kind": "list",
          "source": "telemetry.quality_score",
          "filter": "quality_score < 0.7 AND outcome == 'near_miss'",
          "fields": ["task_id", "task_type", "quality_score", "latency_ms", "timestamp"],
          "sort": [{ "field": "quality_score", "direction": "desc" }],
          "limit": 25,
          "window": "30d",
          "empty_state": "No near misses recorded."
        }
      ],
      "actions": [
        {
          "id": "export_learning_daily",
          "label": "Export",
          "kind": "button",
          "icon": "download",
          "action": "export.panels",
          "target": "reports/learning_daily.md",
          "format": "markdown",
          "payload": { "panels": "current", "window": "30d", "include_empty_panels": true },
          "confirm": "Write current panel set to reports/learning_daily.md?",
          "success_message": "Learning daily report written to reports/learning_daily.md"
        }
      ],
      "empty_state": "No learning telemetry available."
    },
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
        },
        {
          "id": "coverage_by_task_type",
          "label": "Coverage by Task Type",
          "kind": "percent",
          "formula": "tasks_with_kb_template / tasks_total",
          "group_by": "task_type",
          "numerator": {
            "source": "tasks",
            "filter": "kb_template_id != null",
            "window": "30d"
          },
          "denominator": {
            "source": "tasks",
            "window": "30d"
          },
          "format": "0.0%",
          "sort": "asc",
          "limit": 10,
          "thresholds": { "warn": 0.6, "critical": 0.4 }
        }
      ],
      "empty_state": "No KB entries recorded in the last 30 days."
    },
    "knowledge.growth.capture": {
      "id": "knowledge.growth.capture