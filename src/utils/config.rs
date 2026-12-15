use anyhow::Result;
use serde::{Deserialize, Serialize};
use std::fs;

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AgentConfig {
    pub name: String,
    pub system_prompt: String,
    pub model: String,
    pub temperature: f64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SystemConfig {
    pub agents: Vec<AgentConfig>,
    pub coding_rules: CodingRules,
    pub scheduler: SchedulerConfig,
    pub telegram: TelegramConfig,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CodingRules {
    pub no_comments: bool,
    pub max_line_length: usize,
    pub require_tests: bool,
    pub forbidden_patterns: Vec<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SchedulerConfig {
    pub daily_review_hour: u8,
    pub enhancement_hour: u8,
    pub weekly_check_day: u8,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TelegramConfig {
    pub enabled: bool,
    pub bot_token: String,
    pub chat_id: String,
}

impl SystemConfig {
    pub fn load(path: &str) -> Result<Self> {
        let content = fs::read_to_string(path)?;
        let config: SystemConfig = serde_yaml::from_str(&content)?;
        Ok(config)
    }

    pub fn default_config() -> Self {
        Self {
            agents: vec![
                AgentConfig {
                    name: "coder".to_string(),
                    system_prompt: "You are a coding agent. Write clean, tested code. No comments allowed.".to_string(),
                    model: "llama3.2".to_string(),
                    temperature: 0.7,
                },
                AgentConfig {
                    name: "researcher".to_string(),
                    system_prompt: "You are a research agent. Analyze topics thoroughly and provide insights.".to_string(),
                    model: "llama3.2".to_string(),
                    temperature: 0.7,
                },
                AgentConfig {
                    name: "reviewer".to_string(),
                    system_prompt: "You are a review agent. Assess risk and confidence before approving.".to_string(),
                    model: "llama3.2".to_string(),
                    temperature: 0.5,
                },
            ],
            coding_rules: CodingRules {
                no_comments: true,
                max_line_length: 120,
                require_tests: true,
                forbidden_patterns: vec![
                    "eval(".to_string(),
                    "exec(".to_string(),
                    "os.system".to_string(),
                ],
            },
            scheduler: SchedulerConfig {
                daily_review_hour: 8,
                enhancement_hour: 23,
                weekly_check_day: 0, // Sunday
            },
            telegram: TelegramConfig {
                enabled: false,
                bot_token: String::new(),
                chat_id: String::new(),
            },
        }
    }

    pub fn get_agent_config(&self, name: &str) -> Option<&AgentConfig> {
        self.agents.iter().find(|a| a.name == name)
    }
}
