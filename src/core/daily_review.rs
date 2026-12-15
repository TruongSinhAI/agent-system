use anyhow::Result;
use super::task_store::TaskStore;
use super::logger::ActionLogger;
use super::eval_scorer::EvalScorer;

pub struct DailyReviewGenerator {
    task_store: TaskStore,
    logger: ActionLogger,
    eval_scorer: EvalScorer,
}

impl DailyReviewGenerator {
    pub fn new() -> Result<Self> {
        Ok(Self {
            task_store: TaskStore::new("logs/tasks.db")?,
            logger: ActionLogger::new("logs/actions.db")?,
            eval_scorer: EvalScorer::new(),
        })
    }

    pub fn generate_daily_summary(&self, date: &str) -> Result<String> {
        let tasks = self.task_store.get_pending_tasks()?;
        let logs = self.logger.get_daily_logs(date)?;

        let eval_summary = self.eval_scorer.batch_evaluate(&logs);
        let patterns = self.eval_scorer.identify_patterns(&eval_summary);

        let pending_reviews = self.task_store.get_tasks_needing_review()?;

        let mut summary = format!(
            "📊 Daily Agent Report - {}\n\nTasks Today: {}\n- Pending: {}\n\nPerformance:\n- Success Rate: {:.1}%\n- Average Score: {:.2}/10\n\nPending Reviews ({}):\n",
            date,
            tasks.len(),
            tasks.iter().filter(|t| t.status == "pending").count(),
            eval_summary.success_rate,
            eval_summary.avg_score,
            pending_reviews.len()
        );

        for (i, task) in pending_reviews.iter().take(10).enumerate() {
            summary.push_str(&format!(
                "{}. [{}] {}...\n",
                i + 1,
                task.priority,
                &task.description.chars().take(80).collect::<String>()
            ));
        }

        if !patterns.is_empty() {
            summary.push_str("\n⚠️ Patterns Detected:\n");
            for pattern in patterns {
                summary.push_str(&format!("- {}\n", pattern));
            }
        }

        summary.push_str("\nReply with 'approve <id>', 'reject <id> <reason>', or 'details <id>' to manage tasks.");

        Ok(summary)
    }
}
