use anyhow::{Result, Context};
use super::logger::ActionLogger;
use super::task_store::TaskStore;
use super::knowledge_builder::KnowledgeBuilder;
use super::auto_committer::AutoCommitter;
use crate::llm::client::LlmClient;
use crate::core::propose_probe_compose::ProposeProbeCompose;
use crate::core::contrastive_evaluator::ContrastiveEvaluator;
use crate::core::harness_ledger::HarnessLedger;
use std::fs;
use std::path::Path;

pub struct RealEnhancementAgent {
    logger: ActionLogger,
    task_store: TaskStore,
    knowledge_builder: KnowledgeBuilder,
    committer: AutoCommitter,
    llm_client: LlmClient,
    ppc: ProposeProbeCompose,
    evaluator: ContrastiveEvaluator,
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
            ppc: ProposeProbeCompose::new(llm_client.clone()),
            evaluator: ContrastiveEvaluator::new(llm_client.clone()),
            llm_client,
        })
    }

    pub fn run_harness_refinement(&mut self, task_description: &str, base_harness: &str) -> Result<String> {
        println!("Running Harness2-style refinement for: {}", &task_description.chars().take(50).collect::<String>());
        
        let refined = self.ppc.run_full_cycle(task_description, base_harness)?;
        
        // Contrastive evaluation: only keep if improved
        let eval_result = self.evaluator.evaluate(task_description, base_harness, &refined)?;
        
        println!("Contrastive eval: base={:.1} refined={:.1} improvement={:.1} verdict={}",
            eval_result.base_score, eval_result.refined_score, eval_result.improvement, eval_result.verdict);
        
        if self.evaluator.should_keep(&eval_result) {
            println!("Keeping refined harness (improvement confirmed)");
            Ok(refined)
        } else {
            println!("Rejecting refinement (no significant improvement)");
            Ok(base_harness.to_string())
        }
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
            r#"You are an AI system improvement analyst. Analyze the following system performance data and suggest specific improvements OR new features.

SYSTEM PERFORMANCE:
- Total tasks today: {}
- Success rate: {:.1}%
- Failed tasks (last 7 days): {}

RECENT FAILURES:
{}

KNOWLEDGE BASE:
- Total entries: {}

Based on this data, suggest 1-5 specific improvements or new features. Respond ONLY with valid JSON in this exact format:
{{"improvements": [{{"type": "prompt_tweak|rule_update|knowledge_integration|code_fix|new_feature", "target_file": "path/to/file", "change": "specific change description", "reason": "why this is valuable"}}]}}

IMPORTANT: 
- For new features, propose complete implementations (e.g., new CLI command, new agent type, dashboard widget)
- Be concrete about what to add/modify/create
- Prioritize changes that compound over time"#,
            total_tasks,
            success_rate,
            failed_tasks.len(),
            failure_reasons.join("\n"),
            knowledge_stats.get("total_entries").and_then(|v| v.as_i64()).unwrap_or(0)
        );

        let response = self.llm_client.simple_complete(
            "You are a precise system improvement analyst. Always respond with valid JSON only.",
            &prompt,
            "llama3.2",
        )?;

        // Try to extract JSON from markdown code blocks first
        let mut json_str = None;
        
        if let Some(block_start) = response.find("```json") {
            if let Some(block_end) = response[block_start+7..].find("```") {
                json_str = Some(response[block_start+7..block_start+7+block_end].trim().to_string());
            }
        }
        
        // Fallback: find first { and matching }
        if json_str.is_none() {
            if let Some(start) = response.find('{') {
                let mut depth = 0;
                let mut end_pos = None;
                
                for (i, ch) in response[start..].char_indices() {
                    match ch {
                        '{' => depth += 1,
                        '}' => {
                            depth -= 1;
                            if depth == 0 {
                                end_pos = Some(start + i);
                                break;
                            }
                        }
                        _ => {}
                    }
                }
                
                if let Some(end) = end_pos {
                    json_str = Some(response[start..=end].to_string());
                }
            }
        }

        match json_str {
            Some(json) => serde_json::from_str(&json).context("Failed to parse LLM response as JSON"),
            None => Ok(serde_json::json!({"improvements": []})),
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
        let target_path = Path::new(&proposal.target_file);
        
        // Create parent directories if needed
        if let Some(parent) = target_path.parent() {
            fs::create_dir_all(parent)
                .context(format!("Failed to create directory {}", parent.display()))?;
        }

        // Write the file (creates new or overwrites existing)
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