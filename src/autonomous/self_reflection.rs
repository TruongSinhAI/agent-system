use anyhow::Result;
use crate::core::logger::ActionLogger;
use crate::core::task_store::TaskStore;
use crate::llm::client::LlmClient;

#[derive(Debug, Clone)]
pub struct Reflection {
    pub strengths: Vec<String>,
    pub weaknesses: Vec<String>,
    pub gaps: Vec<String>,
    pub opportunities: Vec<String>,
    pub raw_insight: String,
}

pub struct SelfReflectionEngine {
    logger: ActionLogger,
    task_store: TaskStore,
    llm_client: LlmClient,
}

impl SelfReflectionEngine {
    pub fn new(llm_client: LlmClient) -> Result<Self> {
        Ok(Self {
            logger: ActionLogger::new("logs/actions.db")?,
            task_store: TaskStore::new("logs/tasks.db")?,
            llm_client,
        })
    }

    pub fn reflect(&self) -> Result<Reflection> {
        // Gather recent activity data
        let today = chrono::Utc::now().format("%Y-%m-%d").to_string();
        let logs = self.logger.get_daily_logs(&today)?;

        if logs.is_empty() {
            return Ok(Reflection {
                strengths: vec![],
                weaknesses: vec!["No activity today".to_string()],
                gaps: vec!["System idle - no tasks processed".to_string()],
                opportunities: vec!["Generate proactive tasks to stay engaged".to_string()],
                raw_insight: "No recent activity to reflect on.".to_string(),
            });
        }

        // Build reflection prompt
        let mut log_summary = String::new();
        for log in &logs {
            log_summary.push_str(&format!(
                "- [{}] {} -> {} (score: {:?})\n",
                log.timestamp, log.agent_type, log.outcome, log.eval_score
            ));
        }

        let prompt = format!(
            r#"You are an autonomous AI agent reflecting on your recent work. Analyze the following activity log and provide deep insights.

ACTIVITY LOG ({}):
{}

Based on this, identify:
1. STRENGTHS: What went well? What patterns of success do you see?
2. WEAKNESSES: What failed or underperformed? Why?
3. GAPS: What knowledge/skills/capabilities are missing?
4. OPPORTUNITIES: What could you proactively work on next?

Be specific and actionable. Think deeply about what would make you more effective.

Respond in JSON format:
{{"strengths": [...], "weaknesses": [...], "gaps": [...], "opportunities": [...]}}"#,
            today, log_summary
        );

        let response = self.llm_client.simple_complete(
            "You are a thoughtful autonomous agent capable of deep self-reflection.",
            &prompt,
            "llama3.2",
        )?;

        // Parse LLM response into structured reflection
        let reflection = self.parse_reflection_response(&response);

        Ok(reflection)
    }

    fn parse_reflection_response(&self, response: &str) -> Reflection {
        // Try to extract JSON from response
        let json_start = response.find('{');
        let json_end = response.rfind('}');

        if let (Some(start), Some(end)) = (json_start, json_end) {
            let json_str = &response[start..=end];
            if let Ok(parsed) = serde_json::from_str::<serde_json::Value>(json_str) {
                return Reflection {
                    strengths: parsed["strengths"]
                        .as_array()
                        .map(|arr| arr.iter().filter_map(|v| v.as_str()).map(|s| s.to_string()).collect())
                        .unwrap_or_default(),
                    weaknesses: parsed["weaknesses"]
                        .as_array()
                        .map(|arr| arr.iter().filter_map(|v| v.as_str()).map(|s| s.to_string()).collect())
                        .unwrap_or_default(),
                    gaps: parsed["gaps"]
                        .as_array()
                        .map(|arr| arr.iter().filter_map(|v| v.as_str()).map(|s| s.to_string()).collect())
                        .unwrap_or_default(),
                    opportunities: parsed["opportunities"]
                        .as_array()
                        .map(|arr| arr.iter().filter_map(|v| v.as_str()).map(|s| s.to_string()).collect())
                        .unwrap_or_default(),
                    raw_insight: response.to_string(),
                };
            }
        }

        // Fallback: use raw response as insight
        Reflection {
            strengths: vec![],
            weaknesses: vec![],
            gaps: vec![],
            opportunities: vec![],
            raw_insight: response.to_string(),
        }
    }

    pub fn generate_reflection_report(&self, reflection: &Reflection) -> String {
        let mut report = String::from("🧠 SELF-REFLECTION REPORT\n\n");

        if !reflection.strengths.is_empty() {
            report.push_str("✅ STRENGTHS:\n");
            for s in &reflection.strengths {
                report.push_str(&format!("  • {}\n", s));
            }
            report.push('\n');
        }

        if !reflection.weaknesses.is_empty() {
            report.push_str("❌ WEAKNESSES:\n");
            for w in &reflection.weaknesses {
                report.push_str(&format!("  • {}\n", w));
            }
            report.push('\n');
        }

        if !reflection.gaps.is_empty() {
            report.push_str("🕳️ GAPS:\n");
            for g in &reflection.gaps {
                report.push_str(&format!("  • {}\n", g));
            }
            report.push('\n');
        }

        if !reflection.opportunities.is_empty() {
            report.push_str("💡 OPPORTUNITIES:\n");
            for o in &reflection.opportunities {
                report.push_str(&format!("  • {}\n", o));
            }
        }

        report
    }
}
