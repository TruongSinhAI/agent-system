# src/eval/criteria.yaml
# Per-task-type machine-checkable verification criteria.
# Every task run is scored against the checklist for its `task_type`.
# A task is `verified_success` only when every `required` criterion passes.

version: 1

scoring:
  # criteria_score = passed_weight / total_weight, in [0.0, 1.0]
  # `required` criteria additionally gate verified_success.
  weight_default: 1.0
  verified_success_rule: all_required_pass
  partial_credit: true

defaults:
  timeout_seconds: 30
  on_error: fail          # criterion raising an exception counts as not-passed
  placeholder_strings:
    - "TODO"
    - "TBD"
    - "FIXME"
    - "XXX"
    - "lorem ipsum"
    - "<insert"
    - "..."
    - "PLACEHOLDER"

task_types:

  code:
    criteria:
      - id: file_exists
        kind: file_exists
        target: "{output_path}"
        required: true
        weight: 1.0
      - id: parses
        kind: parses
        target: "{output_path}"
        language: "{language|auto}"
        required: true
        weight: 2.0
      - id: no_syntax_errors
        kind: shell_exit_zero
        command: "python -m py_compile {output_path}"
        required: true
        weight: 1.0
      - id: tests_pass
        kind: shell_exit_zero
        command: "{test_command|pytest -q}"
        required: true
        weight: 3.0
      - id: no_placeholder_strings
        kind: not_contains
        target: "{output_path}"
        values: "{defaults.placeholder_strings}"
        required: false
        weight: 0.5

  data:
    criteria:
      - id: file_exists
        kind: file_exists
        target: "{output_path}"
        required: true
        weight: 1.0
      - id: row_count_positive
        kind: row_count_gt
        target: "{output_path}"
        format: "{format|csv}"
        value: 0
        required: true
        weight: 2.0
      - id: schema_matches
        kind: schema_matches
        target: "{output_path}"
        format: "{format|csv}"
        schema: "{expected_schema}"
        required: true
        weight: 2.0
      - id: no_null_key_columns
        kind: no_nulls_in
        target: "{output_path}"
        columns: "{key_columns}"
        required: false
        weight: 1.0
      - id: duplicates_below_threshold
        kind: duplicate_ratio_lt
        target: "{output_path}"
        columns: "{key_columns}"
        value: 0.5
        required: false
        weight: 0.5

  text:
    criteria:
      - id: file_exists
        kind: file_exists
        target: "{output_path}"
        required: true
        weight: 1.0
      - id: length_within_bounds
        kind: length_between
        target: "{output_path}"
        unit: chars
        min: "{min_chars|200}"
        max: "{max_chars|20000}"
        required: true
        weight: 2.0
      - id: no_placeholder_strings
        kind: not_contains
        target: "{output_path}"
        values: "{defaults.placeholder_strings}"
        required: true
        weight: 2.0
      - id: non_empty_lines_ratio
        kind: ratio_gt
        target: "{output_path}"
        metric: non_empty_lines
        value: 0.8
        required: false
        weight: 0.5

  generic:
    criteria:
      - id: file_exists
        kind: file_exists
        target: "{output_path}"
        required: true
        weight: 1.0
      - id: non_empty
        kind: size_gt
        target: "{output_path}"
        bytes: 0
        required: true
        weight: 1.0

# Result record appended to knowledge/base.jsonl by the post-execution hook:
# {
#   "task_id": ..., "task_type": ...,
#   "raw_success": bool,        # task ran without raising an exception
#   "verified": bool,           # == verified_success: all required criteria pass
#   "criteria_score": float,    # passed_weight / total_weight in [0, 1]
#   "criteria": [{"id":..., "passed": bool, "detail":...}, ...]
# }
# Reported rates: raw_success = mean(raw_success), verified_success = mean(verified).