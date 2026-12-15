use anyhow::Result;
use crate::llm::client::LlmClient;
use serde_json::Value;

pub struct ContrastiveEvaluator {
    llm_client: LlmClient,
}

#[derive(Debug, Clone)]
pub struct EvaluationResult {
    pub base_score: f64,
    pub refined_score: f64,
    pub improvement: f64,
    pub verdict: String,
    pub reasoning: String,
}

impl ContrastiveEvaluator {
    pub fn new(llm_client: LlmClient) -> Self {
        Self { llm_client }
    }

    pub fn evaluate(&self, task_description: &str, base_harness: &str, refined_harness: &str) -> Result<EvaluationResult> {
        let prompt = format!(
            r#"You are a contrastive evaluator. Compare two harnesses on the same task and score each 0-10.

TASK: {}

BASE HARNESS:
{}

REFINED HARNESS:
{}

Score each harness 0-10 on: correctness, efficiency, robustness. Then give overall verdict.

Respond in JSON: {{"base_score": X.X, "refined_score": Y.Y, "improvement": Z.Z, "verdict": "keep|reject", "reasoning": "..."}}"#,
            task_description,
            base_harness,
            refined_harness
        );

        let response = self.llm_client.simple_complete(
            "You are a precise contrastive evaluator.",
            &prompt,
            "llama3.2",
        )?;

        let json_start = response.find('{');
        let json_end = response.rfind('}');

        if let (Some(start), Some(end)) = (json_start, json_end) {
            let json_str = &response[start..=end];
            let parsed: Value = serde_json::from_str(json_str)?;
            
            Ok(EvaluationResult {
                base_score: parsed.get("base_score").and_then(|v| v.as_f64()).unwrap_or(0.0),
                refined_score: parsed.get("refined_score").and_then(|v| v.as_f64()).unwrap_or(0.0),
                improvement: parsed.get("improvement").and_then(|v| v.as_f64()).unwrap_or(0.0),
                verdict: parsed.get("verdict").and_then(|v| v.as_str()).unwrap_or("reject").to_string(),
                reasoning: parsed.get("reasoning").and_then(|v| v.as_str()).unwrap_or("").to_string(),
            })
        } else {
            Ok(EvaluationResult {
                base_score: 0.0,
                refined_score: 0.0,
                improvement: 0.0,
                verdict: "reject".to_string(),
                reasoning: "Failed to parse evaluation".to_string(),
            })
        }
    }

    pub fn should_keep(&self, result: &EvaluationResult) -> bool {
        result.verdict == "keep" && result.improvement > 0.5
    }
}