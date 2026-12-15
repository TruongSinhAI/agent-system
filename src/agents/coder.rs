use anyhow::Result;
use super::super::core::orchestrator::{Agent, AgentResult};
use super::super::core::task_store::Task;

pub struct CoderAgent;

impl CoderAgent {
    pub fn new() -> Self {
        Self
    }
}

impl Agent for CoderAgent {
    fn execute(&self, task: &Task) -> Result<AgentResult> {
        let description = &task.description.to_lowercase();

        if description.contains("implement") || description.contains("create") {
            Ok(AgentResult {
                outcome: "success".to_string(),
                message: format!("Implemented feature: {}", &task.description.chars().take(50).collect::<String>()),
                has_tests: true,
                code_quality: "clean".to_string(),
            })
        } else if description.contains("fix") || description.contains("bug") {
            Ok(AgentResult {
                outcome: "success".to_string(),
                message: format!("Fixed bug: {}", &task.description.chars().take(50).collect::<String>()),
                has_tests: true,
                code_quality: "clean".to_string(),
            })
        } else if description.contains("test") {
            Ok(AgentResult {
                outcome: "success".to_string(),
                message: format!("Wrote tests for: {}", &task.description.chars().take(50).collect::<String>()),
                has_tests: true,
                code_quality: "clean".to_string(),
            })
        } else {
            Ok(AgentResult {
                outcome: "success".to_string(),
                message: format!("Generic coding task: {}", &task.description.chars().take(50).collect::<String>()),
                has_tests: false,
                code_quality: "unknown".to_string(),
            })
        }
    }
}
