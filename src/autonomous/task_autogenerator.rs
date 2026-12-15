use anyhow::Result;
use crate::core::task_store::TaskStore;
use crate::llm::client::LlmClient;
use super::goal_generator::Goal;

pub struct TaskAutoGenerator {
    task_store: TaskStore,
    llm_client: LlmClient,
}

impl TaskAutoGenerator {
    pub fn new(llm_client: LlmClient) -> Result<Self> {
        Ok(Self {
            task_store: TaskStore::new("logs/tasks.db")?,
            llm_client,
        })
    }

    pub fn generate_tasks_from_goal(&self, goal: &Goal) -> Result<Vec<String>> {
        let prompt = format!(
            r#"You are an autonomous AI agent breaking down a goal into concrete, actionable tasks. Given the following goal, create 3-7 specific tasks that can be executed independently.

GOAL: {}
DESCRIPTION: {}
CATEGORY: {}

For each task, provide a clear, actionable description that starts with a verb (e.g., 'Implement...', 'Research...', 'Document...', 'Test...').

Respond with one task per line, numbered:
1. Task description here
2. Another task description here
..."#,
            goal.title, goal.description, goal.category
        );

        let response = self.llm_client.simple_complete(
            "You are a planning-focused autonomous agent that decomposes goals into executable tasks.",
            &prompt,
            "llama3.2",
        )?;

        self.parse_tasks_response(&response)
    }

    fn parse_tasks_response(&self, response: &str) -> Result<Vec<String>> {
        let mut tasks = Vec::new();

        for line in response.lines() {
            let trimmed = line.trim();

            // Skip empty lines and non-task lines
            if trimmed.is_empty() || !trimmed.chars().next().unwrap_or(' ').is_numeric() {
                continue;
            }

            // Extract task text after number and dot
            if let Some(dot_pos) = trimmed.find('.') {
                let task_text = trimmed[dot_pos + 1..].trim().to_string();
                if !task_text.is_empty() && task_text.len() > 10 {
                    tasks.push(task_text);
                }
            }
        }

        // Fallback: split by newlines if no numbered format found
        if tasks.is_empty() {
            for line in response.lines() {
                let trimmed = line.trim();
                if !trimmed.is_empty() && trimmed.len() > 10 {
                    tasks.push(trimmed.to_string());
                }
            }
        }

        Ok(tasks)
    }

    pub fn auto_create_tasks(&mut self, goal: &Goal) -> Result<Vec<i64>> {
        let task_descriptions = self.generate_tasks_from_goal(goal)?;
        let mut created_ids = Vec::new();

        for desc in task_descriptions {
            let id = self.task_store.add_task(&desc, "autonomous", &goal.priority)?;
            created_ids.push(id);
            println!("Auto-created task {}: {}", id, &desc.chars().take(60).collect::<String>());
        }

        Ok(created_ids)
    }

    pub fn format_generated_tasks(&self, tasks: &[String]) -> String {
        let mut output = String::from("📋 AUTO-GENERATED TASKS\n\n");

        for (i, task) in tasks.iter().enumerate() {
            output.push_str(&format!("{}. {}\n", i + 1, task));
        }

        output
    }
}
