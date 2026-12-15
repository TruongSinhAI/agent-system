use anyhow::Result;
use crate::llm::client::LlmClient;

#[derive(Debug, Clone)]
pub struct CuriosityTopic {
    pub topic: String,
    pub reason: String,
    pub questions: Vec<String>,
}

pub struct CuriosityModule {
    llm_client: LlmClient,
}

impl CuriosityModule {
    pub fn new(llm_client: LlmClient) -> Self {
        Self { llm_client }
    }

    pub fn explore_topics(&self, current_focus: &str) -> Result<Vec<CuriosityTopic>> {
        let prompt = format!(
            r#"You are an intellectually curious autonomous AI agent. Your current focus is: {}

Based on this focus, identify 3-5 topics that would naturally extend your knowledge or help you become more effective. For each topic:
1. TOPIC: What specifically to learn/explore
2. REASON: Why this topic is relevant and interesting
3. QUESTIONS: 2-3 specific questions you want answered about this topic

Think like a curious researcher who wants to deepen understanding and make unexpected connections.

Respond in JSON format:
{{"topics": [{{"topic": "...", "reason": "...", "questions": [...]}}]}}"#,
            current_focus
        );

        let response = self.llm_client.simple_complete(
            "You are a deeply curious autonomous agent with intellectual passion.",
            &prompt,
            "llama3.2",
        )?;

        self.parse_curiosity_response(&response)
    }

    fn parse_curiosity_response(&self, response: &str) -> Result<Vec<CuriosityTopic>> {
        let json_start = response.find('{');
        let json_end = response.rfind('}');

        if let (Some(start), Some(end)) = (json_start, json_end) {
            let json_str = &response[start..=end];
            if let Ok(parsed) = serde_json::from_str::<serde_json::Value>(json_str) {
                if let Some(topics_array) = parsed["topics"].as_array() {
                    let topics: Vec<CuriosityTopic> = topics_array
                        .iter()
                        .filter_map(|t| {
                            Some(CuriosityTopic {
                                topic: t["topic"].as_str()?.to_string(),
                                reason: t["reason"].as_str()?.to_string(),
                                questions: t["questions"]
                                    .as_array()
                                    .map(|arr| arr.iter().filter_map(|v| v.as_str()).map(|s| s.to_string()).collect())
                                    .unwrap_or_default(),
                            })
                        })
                        .collect();

                    return Ok(topics);
                }
            }
        }

        // Fallback: generate default curiosity topics
        Ok(vec![
            CuriosityTopic {
                topic: "Recent advances in AI agents".to_string(),
                reason: "Staying current with field developments helps improve capabilities".to_string(),
                questions: vec![
                    "What new architectures are emerging?".to_string(),
                    "How are multi-agent systems evolving?".to_string(),
                ],
            },
        ])
    }

    pub fn format_curiosity_topics(&self, topics: &[CuriosityTopic]) -> String {
        let mut output = String::from("🔍 CURIOSITY EXPLORATION\n\n");

        for (i, topic) in topics.iter().enumerate() {
            output.push_str(&format!("{}. {}\n   Reason: {}\n", i + 1, topic.topic, topic.reason));

            if !topic.questions.is_empty() {
                output.push_str("   Questions to explore:\n");
                for q in &topic.questions {
                    output.push_str(&format!("     - {}\n", q));
                }
            }
            output.push('\n');
        }

        output
    }
}
