use anyhow::Result;
use super::super::core::orchestrator::{Agent, AgentResult};
use super::super::core::task_store::Task;

pub struct ReviewerAgent;

impl ReviewerAgent {
    pub fn new() -> Self {
        Self
    }
}

impl Agent for ReviewerAgent {
    fn execute(&self, task: &Task) -> Result<AgentResult> {
        let description = &task.description.to_lowercase();

        if description.contains("review") || description.contains("approve") {
            let risk_level = self.assess_risk(description);
            let confidence = self.assess_confidence(description);
            let should_auto_approve = risk_level == "low" && confidence >= 0.8;

            Ok(AgentResult {
                outcome: "success".to_string(),
                message: format!(
                    "Reviewed: {} (risk: {}, auto-approve: {})",
                    &task.description.chars().take(50).collect::<String>(),
                    risk_level,
                    should_auto_approve
                ),
                has_tests: false,
                code_quality: "unknown".to_string(),
            })
        } else if description.contains("check") || description.contains("audit") {
            Ok(AgentResult {
                outcome: "success".to_string(),
                message: format!("Performed check: {}", &task.description.chars().take(50).collect::<String>()),
                has_tests: false,
                code_quality: "unknown".to_string(),
            })
        } else {
            Ok(AgentResult {
                outcome: "success".to_string(),
                message: format!("Generic review task: {}", &task.description.chars().take(50).collect::<String>()),
                has_tests: false,
                code_quality: "unknown".to_string(),
            })
        }
    }
}

impl ReviewerAgent {
    fn assess_risk(&self, description: &str) -> &'static str {
        let high_risk_keywords = ["delete", "remove", "drop", "production", "external", "deploy"];
        let medium_risk_keywords = ["update", "modify", "change", "refactor"];

        if high_risk_keywords.iter().any(|kw| description.contains(kw)) {
            "high"
        } else if medium_risk_keywords.iter().any(|kw| description.contains(kw)) {
            "medium"
        } else {
            "low"
        }
    }

    fn assess_confidence(&self, description: &str) -> f64 {
        let clear_keywords = ["create", "implement", "add", "fix", "test"];
        let vague_keywords = ["maybe", "possibly", "not sure", "unclear"];

        let mut confidence = 0.5;

        if clear_keywords.iter().any(|kw| description.contains(kw)) {
            confidence += 0.3;
        }
        if vague_keywords.iter().any(|kw| description.contains(kw)) {
            confidence -= 0.3;
        }

        (confidence as f64).max(0.0).min(1.0)
    }
}
