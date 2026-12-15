use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct EvalResult {
    pub score: f64,
    pub feedback: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct BatchEvalSummary {
    pub total: usize,
    pub success_rate: f64,
    pub avg_score: f64,
    pub low_scores: Vec<(String, f64)>,
    pub high_scores: Vec<(String, f64)>,
}

pub struct EvalScorer {
    quality_threshold: f64,
}

impl EvalScorer {
    pub fn new() -> Self {
        Self {
            quality_threshold: 5.0,
        }
    }

    pub fn score_task_completion(&self, outcome: &str, duration_ms: Option<i64>, has_tests: bool, code_quality: &str) -> EvalResult {
        let mut score: f64 = 5.0;
        let mut feedback_parts = Vec::new();

        // Outcome scoring
        match outcome {
            "success" => {
                score += 2.0;
                feedback_parts.push("Task completed successfully".to_string());
            }
            "partial" => {
                feedback_parts.push("Task partially completed".to_string());
            }
            _ => {
                score -= 3.0;
                feedback_parts.push("Task failed".to_string());
            }
        }

        // Duration scoring
        if let Some(duration) = duration_ms {
            if duration > 120_000 {
                score -= 1.0;
                feedback_parts.push(format!("Slow execution ({}ms)", duration));
            } else if duration < 30_000 && duration > 0 {
                score += 0.5;
                feedback_parts.push("Efficient execution".to_string());
            }
        }

        // Tests scoring
        if has_tests {
            score += 1.0;
            feedback_parts.push("Tests included".to_string());
        } else {
            score -= 0.5;
            feedback_parts.push("No tests".to_string());
        }

        // Code quality scoring
        match code_quality {
            "clean" => {
                score += 1.0;
                feedback_parts.push("Clean code".to_string());
            }
            "messy" => {
                score -= 1.5;
                feedback_parts.push("Messy code detected".to_string());
            }
            _ => {}
        }

        // Clamp score
        let final_score = score.max(0.0).min(10.0);
        let feedback = feedback_parts.join("; ");

        EvalResult {
            score: final_score,
            feedback,
        }
    }

    pub fn batch_evaluate(&self, logs: &[crate::core::logger::ActionLog]) -> BatchEvalSummary {
        if logs.is_empty() {
            return BatchEvalSummary {
                total: 0,
                success_rate: 0.0,
                avg_score: 0.0,
                low_scores: Vec::new(),
                high_scores: Vec::new(),
            };
        }

        let mut scores = Vec::new();
        let mut low_scores = Vec::new();
        let mut high_scores = Vec::new();

        for log in logs {
            let eval_result = self.score_task_completion(
                &log.outcome,
                log.duration_ms,
                false, // Assuming no test info in logs
                "unknown",
            );

            scores.push(eval_result.score);

            if eval_result.score < self.quality_threshold {
                low_scores.push((log.action.clone(), eval_result.score));
            } else if eval_result.score >= 8.0 {
                high_scores.push((log.action.clone(), eval_result.score));
            }
        }

        let avg_score = scores.iter().sum::<f64>() / scores.len() as f64;
        let success_count = logs.iter().filter(|log| log.outcome == "success").count();
        let success_rate = (success_count as f64 / logs.len() as f64) * 100.0;

        BatchEvalSummary {
            total: logs.len(),
            success_rate,
            avg_score,
            low_scores,
            high_scores,
        }
    }

    pub fn identify_patterns(&self, summary: &BatchEvalSummary) -> Vec<String> {
        let mut patterns = Vec::new();

        if summary.success_rate < 70.0 {
            patterns.push("Low success rate - consider improving agent prompts".to_string());
        }

        if summary.low_scores.len() as f64 > summary.total as f64 * 0.3 {
            patterns.push("Many low-scoring tasks - review coding rules strictness".to_string());
        }

        if summary.avg_score < 6.0 {
            patterns.push("Average score below target - overall quality needs improvement".to_string());
        }

        patterns
    }
}
