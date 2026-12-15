```yaml
# =============================================================================
# eval/golden/tasks.yaml
#
# Golden-task regression suite for prompt / config changes.
#
# Replay:
#   python -m src.eval.golden_replay --suite core --model <model> \
#     --out reports/replay-<ts>.json
#
# Required CI check ("golden-replay") and required pre-deploy gate.
# Exits non-zero on ANY newly degraded case (pass -> fail), hard error,
# timeout, schema violation, or judge score below threshold.
# Intentional prompt/model changes must be accepted with:
#   python -m src.eval.golden_replay --suite core --model <model> --update-baseline
# =============================================================================

schema_version: "1.0"
suite:
  name: core
  description: >
    Representative slice of production traffic. Every supported task category
    is covered by at least two tasks so that a category-level regression is
    always visible in the replay diff.
  baseline:
    path: eval/golden/baselines/core.json
    format: json
    record_fields:
      - status
      - assertion_result
      - judge_score
      - latency_ms
      - tokens_in
      - tokens_out
      - prompt_hash
      - config_hash
  gate:
    fail_on:
      - newly_degraded        # any case that passed in the baseline and now fails
      - assertion_failure
      - schema_violation
      - judge_below_threshold
      - hard_error
      - timeout
    warn_on:
      - flaky                 # non-deterministic pass/fail across retries
      - latency_regression    # p95 latency > 1.5x baseline
    warn_blocks_release: false
    retries: 1
    judge_threshold_default: 0.75
    ci_required: true         # required status check: golden-replay
    pre_deploy_required: true # must pass before any deploy/promote step
    update_baseline_flag: "--update-baseline"
    update_baseline_requires_review: true

# -----------------------------------------------------------------------------
# Assertion types supported by the replay harness
# -----------------------------------------------------------------------------
assertion_types:
  exact:
    description: Normalized string equality (unicode NFKC, trailing whitespace trimmed).
    fields: [expected]
  regex:
    description: Python `re.search` against the full completion; must match exactly once.
    fields: [pattern, flags]
  schema:
    description: >
      Output must parse as JSON and validate against the inline JSON Schema.
      Use `extract_from` when the payload is wrapped in prose or code fences.
    fields: [schema, extract_from]
  judge:
    description: >
      LLM-as-judge rubric score in [0,1]; passes when score >= threshold.
      Judge model is pinned in eval/golden/judge.yaml and never replayed
      against the model under test.
    fields: [rubric, threshold, judge_model]

# -----------------------------------------------------------------------------
# Category coverage map (harness asserts every category has >= 2 tasks)
# -----------------------------------------------------------------------------
categories:
  retrieval_qa:            { weight: 1.0, min_tasks: 2 }
  summarization:           { weight: 1.0, min_tasks: 2 }
  classification:          { weight: 0.8, min_tasks: 2 }
  code_generation:         { weight: 1.2, min_tasks: 2 }
  math_reasoning:          { weight: 1.0, min_tasks: 2 }
  structured_extraction:   { weight: 1.0, min_tasks: 2 }
  tool_calling:            { weight: 1.2, min_tasks: 2 }
  instruction_following:   { weight: 1.0, min_tasks: 2 }
  safety_refusal:          { weight: 1.5, min_tasks: 2 }
  long_context:            { weight: 0.8, min_tasks: 1 }

# -----------------------------------------------------------------------------
# Tasks
# -----------------------------------------------------------------------------
tasks:
  # ---------------------------------------------------------------- retrieval_qa
  - id: core-rag-001
    category: retrieval_qa
    priority: p0
    tags: [rag, grounded, citation]
    input: