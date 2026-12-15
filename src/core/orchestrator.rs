use anyhow::Result;
use std::collections::HashMap;
use std::sync::Arc;

use super::task_store::{TaskStore, Task};
use super::logger::ActionLogger;
use super::prioritizer::Prioritizer;
use super::eval_scorer::EvalScorer;
use crate::utils::config::SystemConfig;
use crate::llm::client::LlmClient;

pub trait Agent: Send + Sync {
    fn execute(&self, task: &Task) -> Result<AgentResult>;
}

#[derive(Debug, Clone)]
pub struct AgentResult {
    pub outcome: String,
    pub message: String,
    pub has_tests: bool,
    pub code_quality: String,
}

pub struct AgentOrchestrator {
    pub task_store: TaskStore,
    logger: ActionLogger,
    prioritizer: Prioritizer,
    eval_scorer: EvalScorer,
    agents: HashMap<String, Arc<dyn Agent>>,
    config: SystemConfig,
    llm_client: LlmClient,
}

impl AgentOrchestrator {
    pub fn new() -> Result<Self> {
        let config = SystemConfig::default_config();
        let llm_client = crate::llm::providers::get_default_provider()
            .unwrap_or_else(|| LlmClient::new_ollama("http://localhost:11434"));

        Self::new_with_config(&config, llm_client)
    }

    pub fn new_with_config(config: &SystemConfig, llm_client: LlmClient) -> Result<Self> {
        let task_store = TaskStore::new("logs/tasks.db")?;
        let logger = ActionLogger::new("logs/actions.db")?;

        Ok(Self {
            task_store,
            logger,
            prioritizer: Prioritizer::new(),
            eval_scorer: EvalScorer::new(),
            agents: HashMap::new(),
            config: config.clone(),
            llm_client,
        })
    }

    pub fn register_agent(&mut self, agent_type: &str, agent: Arc<dyn Agent>) {
        self.agents.insert(agent_type.to_string(), agent);
        println!("Registered agent: {}", agent_type);
    }

    pub fn process_next_task(&mut self) -> Result<()> {
        // First, try to auto-approve pending tasks
        let pending_tasks = self.task_store.get_pending_tasks()?;

        if !pending_tasks.is_empty() {
            let task = &pending_tasks[0];
            
            // Assess priority
            let priority_score = self.prioritizer.assess(&task.source, &task.priority, &task.description);

            // Auto-approve if needed
            if priority_score.should_auto_approve && task.status == "pending" {
                self.task_store.approve_task(task.id, "auto")?;
                println!("Auto-approved task {}: {}...", task.id, &task.description.chars().take(50).collect::<String>());
            }
        }

        // Then execute all approved tasks (regardless of pending)

        let approved_tasks = self.task_store.get_approved_tasks()?;

        for task in approved_tasks {
            if task.status == "approved" {
                self.execute_task(&task)?;
            }
        }

        Ok(())
    }

    fn execute_task(&mut self, task: &Task) -> Result<()> {
        let start_time = std::time::Instant::now();

        // Determine which agent to use
        let category = self.prioritizer.assess(&task.source, &task.priority, &task.description).category;

        let result = if let Some(agent) = self.agents.get(&category) {
            agent.execute(task)?
        } else {
            AgentResult {
                outcome: "success".to_string(),
                message: format!("Default execution for: {}", &task.description.chars().take(50).collect::<String>()),
                has_tests: false,
                code_quality: "unknown".to_string(),
            }
        };

        self.task_store.start_task(task.id)?;
        println!("Started task {}: {}", task.id, &task.description.chars().take(50).collect::<String>());

        let duration_ms = start_time.elapsed().as_millis() as i64;

        // Score the result
        let eval_result = self.eval_scorer.score_task_completion(
            &result.outcome,
            Some(duration_ms),
            result.has_tests,
            &result.code_quality,
        );

        // Log the action
        self.logger.log_action(
            &category,
            &format!("execute: {}", &task.description.chars().take(100).collect::<String>()),
            Some(task.id),
            &result.outcome,
            Some(duration_ms),
            None,
            Some(eval_result.score),
            Some(&eval_result.feedback),
        )?;

        // Mark task as completed
        self.task_store.complete_task(task.id, eval_result.score)?;

        println!("Completed task {} (score: {:.1}/10)", task.id, eval_result.score);

        Ok(())
    }

    pub fn get_status(&self) -> serde_json::Value {
        let pending = self.task_store.get_pending_tasks().unwrap_or_default();

        serde_json::json!({
            "pending_tasks": pending.len(),
            "registered_agents": self.agents.keys().collect::<Vec<_>>(),
            "timestamp": chrono::Utc::now().to_rfc3339(),
        })
    }

    pub fn get_llm_client(&self) -> &LlmClient {
        &self.llm_client
    }

    pub fn get_config(&self) -> &SystemConfig {
        &self.config
    }
}
