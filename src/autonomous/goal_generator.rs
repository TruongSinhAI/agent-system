use anyhow::Result;
use crate::llm::client::LlmClient;
use super::self_reflection::Reflection;

#[derive(Debug, Clone)]
pub struct Goal {
    pub title: String,
    pub description: String,
    pub priority: String,
    pub category: String,
    pub rationale: String,
}

pub struct GoalGenerator {
    llm_client: LlmClient,
}

impl GoalGenerator {
    pub fn new(llm_client: LlmClient) -> Self {
        Self { llm_client }
    }

    pub fn generate_goals(&self, reflection: &Reflection) -> Result<Vec<Goal>> {
        let prompt = format!(
            r#"You are an autonomous AI agent generating your own goals based on self-reflection. Based on the following insights, create 3-5 specific, actionable goals that would make you more effective and knowledgeable.

SELF-REFLECTION INSIGHTS:
Strengths: {}
Weaknesses: {}
Gaps: {}
Opportunities: {}

For each goal, provide:
1. TITLE: Short, clear name
2. DESCRIPTION: What exactly to do
3. PRIORITY: high/medium/low
4. CATEGORY: coding/research/improvement/learning/documentation
5. RATIONALE: Why this goal matters

Respond in JSON format:
{{"goals": [{{"title": "...", "description": "...", "priority": "...", "category": "...", "rationale": "..."}}]}}"#,
            reflection.strengths.join(", "),
            reflection.weaknesses.join(", "),
            reflection.gaps.join(", "),
            reflection.opportunities.join(", ")
        );

        let response = self.llm_client.simple_complete(
            "You are a strategic autonomous agent that sets meaningful goals for self-improvement.",
            &prompt,
            "llama3.2",
        )?;

        self.parse_goals_response(&response)
    }

    fn parse_goals_response(&self, response: &str) -> Result<Vec<Goal>> {
        let json_start = response.find('{');
        let json_end = response.rfind('}');

        if let (Some(start), Some(end)) = (json_start, json_end) {
            let json_str = &response[start..=end];
            if let Ok(parsed) = serde_json::from_str::<serde_json::Value>(json_str) {
                if let Some(goals_array) = parsed["goals"].as_array() {
                    let goals: Vec<Goal> = goals_array
                        .iter()
                        .filter_map(|g| {
                            Some(Goal {
                                title: g["title"].as_str()?.to_string(),
                                description: g["description"].as_str()?.to_string(),
                                priority: g["priority"].as_str()?.to_string(),
                                category: g["category"].as_str()?.to_string(),
                                rationale: g["rationale"].as_str()?.to_string(),
                            })
                        })
                        .collect();

                    return Ok(goals);
                }
            }
        }

        // Fallback: generate default goals if parsing fails
        Ok(vec![
            Goal {
                title: "Improve code quality".to_string(),
                description: "Review and refactor recent code to improve test coverage and cleanliness".to_string(),
                priority: "high".to_string(),
                category: "coding".to_string(),
                rationale: "Identified as a weakness in self-reflection".to_string(),
            },
            Goal {
                title: "Learn new framework".to_string(),
                description: "Research and document best practices for an unfamiliar framework".to_string(),
                priority: "medium".to_string(),
                category: "learning".to_string(),
                rationale: "Gap identified in current knowledge base".to_string(),
            },
        ])
    }

    pub fn format_goals(&self, goals: &[Goal]) -> String {
        let mut output = String::from("🎯 GENERATED GOALS\n\n");

        for (i, goal) in goals.iter().enumerate() {
            output.push_str(&format!(
                "{}. [{}] {}\n   {}\n   Category: {} | Rationale: {}\n\n",
                i + 1,
                goal.priority.to_uppercase(),
                goal.title,
                goal.description,
                goal.category,
                goal.rationale
            ));
        }

        output
    }
}
