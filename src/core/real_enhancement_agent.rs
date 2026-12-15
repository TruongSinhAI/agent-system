use anyhow::{Result, Context};
use super::logger::ActionLogger;
use super::task_store::TaskStore;
use super::knowledge_builder::KnowledgeBuilder;
use super::auto_committer::AutoCommitter;
use crate::llm::client::LlmClient;
use std::fs;
use std::path::Path;

pub struct RealEnhancementAgent {
    logger: ActionLogger,
    task_store: TaskStore,
    knowledge_builder: KnowledgeBuilder,
    committer: AutoCommitter,
    llm_client: LlmClient,
}

#[derive(Debug, Clone)]
pub struct ProposedImprovement {
    pub improvement_type: String,
    pub target_file: String,
    pub current_content: String,
    pub new_content: String,
    pub reason: String,
}

impl RealEnhancementAgent {
    pub fn new(repo_path: &str, llm_client: LlmClient) -> Result<Self> {
        Ok(Self {
            logger: ActionLogger::new("logs/actions.db")?,
            task_store: TaskStore::new("logs/tasks.db")?,
            knowledge_builder: KnowledgeBuilder::new("logs/knowledge")?,
            committer: AutoCommitter::new(repo_path),
            llm_client,
        })
    }

    pub fn run_real_enhancement(&mut self) -> Result<Vec<ProposedImprovement>> {
        println!("Running REAL enhancement analysis...");

        let today = chrono::Utc::now().format("%Y-%m-%d").to_string();
        let logs = self.logger.get_daily_logs(&today)?;
        let failed_tasks = self.logger.get_failed_tasks(7)?;
        let knowledge_stats = self.knowledge_builder.get_stats();

        let analysis = self.analyze_with_llm(&logs, &failed_tasks, &knowledge_stats)?;
        
        let proposals = self.generate_proposals_from_analysis(&analysis)?;
        
        let mut applied = Vec::new();
        for proposal in proposals {
            match self.apply_improvement(&proposal) {
                Ok(_) => {
                    println!("Applied: {} -> {}", proposal.improvement_type, proposal.target_file);
                    applied.push(proposal);
                }
                Err(e) => eprintln!("Failed to apply {}: {}", proposal.improvement_type, e),
            }
        }

        if !applied.is_empty() {
            self.commit_changes(&applied)?;
        }

        Ok(applied)
    }

    fn analyze_with_llm(
        &self,
        logs: &[crate::core::logger::ActionLog],
        failed_tasks: &[crate::core::logger::ActionLog],
        knowledge_stats: &serde_json::Value,
    ) -> Result<serde_json::Value> {
        let total_tasks = logs.len();
        let successful = logs.iter().filter(|log| log.outcome == "success").count();
        let success_rate = if total_tasks > 0 { (successful as f64 / total_tasks as f64) * 100.0 } else { 0.0 };

        let mut failure_reasons = Vec::new();
        for task in failed_tasks.iter().take(5) {
            failure_reasons.push(format!("- {}: {}", task.agent_type, task.action));
        }

        let prompt = format!(
            r#"You are an AI system improvement analyst. Analyze the following system performance data and suggest specific improvements.

SYSTEM PERFORMANCE:
- Total tasks today: {}
- Success rate: {:.1}%
- Failed tasks (last 7 days): {}

RECENT FAILURES:
{}

KNOWLEDGE BASE:
- Total entries: {}

Based on this data, suggest 1-5 specific improvements OR new features. For each improvement/feature:
1. Type: One of:
   - "prompt_tweak": Modify agent behavior prompts
   - "rule_update": Update coding standards/rules  
   - "knowledge_integration": Improve knowledge capture/retrieval
   - "code_fix": Fix bugs, error handling, performance issues in existing code
   - "new_feature": Propose and implement a NEW capability (e.g., add CLI command, new agent type, dashboard widget, API endpoint)
2. Target file(s): 
   - Config: "config/system_prompts.yaml", "config/coding_rules.yaml"
   - Code: Any .rs file in src/ (existing files for fixes, NEW files for features like "src/cli/new_command.rs")
3. Specific change needed (be concrete - what to add/modify/create)
4. Reasoning: Why this improvement/feature is valuable

IMPORTANT GUIDELINES:
- For CODE FIXES: Be specific about which file and what exact change (bug fix, refactor, optimization)
- For NEW FEATURES: Propose complete implementations with clear purpose. Examples:
  * Add a new CLI command (e.g., "agent_system analyze-logs", "agent_system export-knowledge")
  * Create a new agent type (e.g., "test_writer_agent" that generates tests for existing code)
  * Add dashboard features (e.g., task timeline visualization, knowledge graph view)
  * Implement new capabilities (e.g., auto-generate documentation from code comments)
- Prioritize changes that compound over time: better memory → smarter decisions → fewer failures → less manual intervention
- If the system has no obvious bugs but lacks useful capabilities, suggest NEW FEATURES instead of forcing fixes.

Respond in JSON format:
{{"improvements": [{{"type": "...", "target_file": "...", "change": "...", "reason": "..."}}]}}"#,
            total_tasks,
            success_rate,
            failed_tasks.len(),
            failure_reasons.join("\n"),
            knowledge_stats.get("total_entries").and_then(|v| v.as_i64()).unwrap_or(0)
        );

        let response = self.llm_client.simple_complete(
            "You are a precise system improvement analyst.",
            &prompt,
            "llama3.2",
        )?;

        let json_start = response.find('{');
        let json_end = response.rfind('}');

        if let (Some(start), Some(end)) = (json_start, json_end) {
            let json_str = &response[start..=end];
            serde_json::from_str(json_str).context("Failed to parse LLM response as JSON")
        } else {
            Ok(serde_json::json!({"improvements": []}))
        }
    }

    fn generate_proposals_from_analysis(&self, analysis: &serde_json::Value) -> Result<Vec<ProposedImprovement>> {
        let mut proposals = Vec::new();

        if let Some(improvements) = analysis.get("improvements").and_then(|v| v.as_array()) {
            for imp in improvements {
                let imp_type = imp.get("type").and_then(|v| v.as_str()).unwrap_or("unknown");
                let target_file = imp.get("target_file").and_then(|v| v.as_str()).unwrap_or("");
                let change = imp.get("change").and_then(|v| v.as_str()).unwrap_or("");
                let reason = imp.get("reason").and_then(|v| v.as_str()).unwrap_or("");

                if target_file.is_empty() || change.is_empty() {
                    continue;
                }

                let current_content = fs::read_to_string(target_file).unwrap_or_default();
                
                let new_content = self.apply_change_to_content(&current_content, change)?;

                proposals.push(ProposedImprovement {
                    improvement_type: imp_type.to_string(),
                    target_file: target_file.to_string(),
                    current_content,
                    new_content,
                    reason: reason.to_string(),
                });
            }
        }

        Ok(proposals)
    }

    fn apply_change_to_content(&self, current: &str, change_instruction: &str) -> Result<String> {
        let prompt = format!(
            r#"You are a file editor. Apply the following change to the file content.

CURRENT FILE CONTENT:
{}

CHANGE INSTRUCTION:
{}

Respond with ONLY the new file content, nothing else."#,
            current,
            change_instruction
        );

        let response = self.llm_client.simple_complete(
            "You are a precise file editor.",
            &prompt,
            "llama3.2",
        )?;

        Ok(response)
    }

    fn apply_improvement(&self, proposal: &ProposedImprovement) -> Result<()> {
        if !Path::new(&proposal.target_file).exists() {
            return Err(anyhow::anyhow!("Target file does not exist: {}", proposal.target_file));
        }

        fs::write(&proposal.target_file, &proposal.new_content)
            .context(format!("Failed to write to {}", proposal.target_file))?;

        Ok(())
    }

    fn commit_changes(&self, proposals: &[ProposedImprovement]) -> Result<()> {
        let files: Vec<&str> = proposals.iter()
            .map(|p| p.target_file.as_str())
            .collect();

        let reason = proposals.iter()
            .map(|p| p.reason.as_str())
            .collect::<Vec<_>>()
            .join("; ");

        self.committer.commit_and_push(
            &format!("enhancement: {} - {}", proposals.len(), reason),
            &files,
        )?;

        Ok(())
    }
}