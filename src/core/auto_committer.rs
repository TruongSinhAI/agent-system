use anyhow::Result;
use super::github_client::GitHubClient;

pub struct AutoCommitter {
    gh: GitHubClient,
}

impl AutoCommitter {
    pub fn new(repo_path: &str) -> Self {
        Self {
            gh: GitHubClient::new(repo_path),
        }
    }

    pub fn commit_and_push(&self, message: &str, files: &[&str]) -> Result<()> {
        self.gh.commit_and_push(message, files)
    }

    pub fn commit_enhancement(&self, enhancement_type: &str, details: serde_json::Value) -> Result<()> {
        match enhancement_type {
            "prompt_tweak" => self.commit_prompt_tweak(details)?,
            "rule_update" => self.commit_rule_update(details)?,
            _ => println!("Unknown enhancement type: {}", enhancement_type),
        }

        Ok(())
    }

    fn commit_prompt_tweak(&self, details: serde_json::Value) -> Result<()> {
        let agent_type = details.get("agent_type").and_then(|v| v.as_str()).unwrap_or("coder_agent");
        let new_text = details.get("new_text").and_then(|v| v.as_str()).unwrap_or("");
        let reason = details.get("reason").and_then(|v| v.as_str()).unwrap_or("improvement");

        // In a real implementation, you would update the YAML file here
        println!("Would update prompt for {}: {}", agent_type, new_text);

        self.gh.commit_and_push(
            &format!("enhancement: update {} prompt - {}", agent_type, reason),
            &["config/system_prompts.yaml"]
        )
    }

    fn commit_rule_update(&self, details: serde_json::Value) -> Result<()> {
        let rule = details.get("rule").and_then(|v| v.as_str()).unwrap_or("");
        let reason = details.get("reason").and_then(|v| v.as_str()).unwrap_or("adjustment");

        println!("Would update rule: {}", rule);

        self.gh.commit_and_push(
            &format!("enhancement: update coding rule '{}' - {}", rule, reason),
            &["config/coding_rules.yaml"]
        )
    }
}
