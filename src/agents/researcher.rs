use anyhow::Result;
use super::super::core::orchestrator::{Agent, AgentResult};
use super::super::core::task_store::Task;

pub struct ResearcherAgent;

impl ResearcherAgent {
    pub fn new() -> Self {
        Self
    }
}

impl Agent for ResearcherAgent {
    fn execute(&self, task: &Task) -> Result<AgentResult> {
        let description = &task.description.to_lowercase();

        if description.contains("research") || description.contains("paper") {
            Ok(AgentResult {
                outcome: "success".to_string(),
                message: format!("Conducted research on: {}", &task.description.chars().take(50).collect::<String>()),
                has_tests: false,
                code_quality: "unknown".to_string(),
            })
        } else if description.contains("analyze") || description.contains("study") {
            Ok(AgentResult {
                outcome: "success".to_string(),
                message: format!("Analyzed topic: {}", &task.description.chars().take(50).collect::<String>()),
                has_tests: false,
                code_quality: "unknown".to_string(),
            })
        } else {
            Ok(AgentResult {
                outcome: "success".to_string(),
                message: format!("Generic research task: {}", &task.description.chars().take(50).collect::<String>()),
                has_tests: false,
                code_quality: "unknown".to_string(),
            })
        }
    }
}
