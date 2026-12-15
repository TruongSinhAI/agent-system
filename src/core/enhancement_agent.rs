use anyhow::Result;
use super::logger::ActionLogger;
use super::task_store::TaskStore;
use super::auto_committer::AutoCommitter;

pub struct EnhancementAgent {
    logger: ActionLogger,
    task_store: TaskStore,
    committer: AutoCommitter,
}

impl EnhancementAgent {
    pub fn new(repo_path: &str) -> Result<Self> {
        Ok(Self {
            logger: ActionLogger::new("logs/actions.db")?,
            task_store: TaskStore::new("logs/tasks.db")?,
            committer: AutoCommitter::new(repo_path),
        })
    }

    pub fn run_daily_enhancement(&mut self, date: &str) -> Result<String> {
        println!("Running daily enhancement for {}...", date);

        let logs = self.logger.get_daily_logs(date)?;
        let failed_tasks = self.logger.get_failed_tasks(7)?;

        let analysis = self.analyze_performance(&logs, &failed_tasks);
        let improvements = self.generate_improvements(&analysis);

        for improvement in improvements.iter() {
            self.apply_improvement(improvement.clone())?;
        }

        let summary = self.generate_summary(&analysis, &improvements);
        println!("Enhancement summary:\n{}", summary);

        Ok(summary)
    }

    fn analyze_performance(&self, logs: &[crate::core::logger::ActionLog], failed_tasks: &[crate::core::logger::ActionLog]) -> serde_json::Value {
        let total_tasks = logs.len();
        let successful = logs.iter().filter(|log| log.outcome == "success").count();
        let success_rate = if total_tasks > 0 { (successful as f64 / total_tasks as f64) * 100.0 } else { 0.0 };

        serde_json::json!({
            "total_tasks": total_tasks,
            "success_rate": success_rate,
            "failed_count": failed_tasks.len(),
        })
    }

    fn generate_improvements(&self, analysis: &serde_json::Value) -> Vec<serde_json::Value> {
        let mut improvements = Vec::new();

        let success_rate = analysis.get("success_rate").and_then(|v| v.as_f64()).unwrap_or(0.0);

        if success_rate < 70.0 {
            improvements.push(serde_json::json!({
                "type": "prompt_tweak",
                "agent_type": "coder_agent",
                "reason": format!("Low success rate ({:.1}%)", success_rate),
                "new_text": "You are a coding agent. Always validate code before committing. Write tests first."
            }));
        }

        improvements
    }

    fn apply_improvement(&mut self, improvement: serde_json::Value) -> Result<()> {
        let enhancement_type = improvement.get("type").and_then(|v| v.as_str()).unwrap_or("unknown");

        self.committer.commit_enhancement(enhancement_type, improvement.clone())?;

        println!("Applied improvement: {}", improvement.get("reason").and_then(|v| v.as_str()).unwrap_or("unknown"));

        Ok(())
    }

    fn generate_summary(&self, analysis: &serde_json::Value, improvements: &[serde_json::Value]) -> String {
        format!(
            "Daily Enhancement Report\n\nPerformance:\n- Total tasks: {}\n- Success rate: {:.1}%\n\nImprovements Applied: {}",
            analysis.get("total_tasks").and_then(|v| v.as_i64()).unwrap_or(0),
            analysis.get("success_rate").and_then(|v| v.as_f64()).unwrap_or(0.0),
            improvements.len()
        )
    }
}
