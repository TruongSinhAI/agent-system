use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PriorityScore {
    pub score: f64,
    pub should_auto_approve: bool,
    pub category: String,
}

pub struct Prioritizer;

impl Prioritizer {
    pub fn new() -> Self {
        Self
    }

    pub fn assess(&self, source: &str, priority: &str, description: &str) -> PriorityScore {
        let mut score: f64 = 0.5;

        // Source-based scoring
        match source {
            "user" => score += 0.3,
            "scheduled" => score += 0.1,
            _ => {}
        }

        // Priority-based scoring
        match priority {
            "high" => score += 0.2,
            "low" => score -= 0.1,
            _ => {}
        }

        // Description analysis
        let desc_lower = description.to_lowercase();

        let urgency_keywords = ["urgent", "asap", "critical", "important", "deadline"];
        if urgency_keywords.iter().any(|kw| desc_lower.contains(kw)) {
            score += 0.2;
        }

        let risk_keywords = ["delete", "remove", "drop", "external", "production"];
        if risk_keywords.iter().any(|kw| desc_lower.contains(kw)) {
            score -= 0.3;
        }

        // Clear vs vague language
        let clear_keywords = ["create", "implement", "add", "fix", "update", "test"];
        let vague_keywords = ["maybe", "possibly", "not sure", "unclear", "explore"];

        if clear_keywords.iter().any(|kw| desc_lower.contains(kw)) {
            score += 0.1;
        }
        if vague_keywords.iter().any(|kw| desc_lower.contains(kw)) {
            score -= 0.2;
        }

        // Clamp score
        score = score.max(0.0).min(1.0);

        let should_auto_approve = source == "user" || (priority == "low" && self.is_routine_task(description));

        let category = self.categorize_task(description);

        PriorityScore {
            score,
            should_auto_approve,
            category,
        }
    }

    fn is_routine_task(&self, description: &str) -> bool {
        let desc_lower = description.to_lowercase();
        let routine_indicators = ["daily", "weekly", "monthly", "routine", "scheduled", "check"];
        routine_indicators.iter().any(|ind| desc_lower.contains(ind))
    }

    fn categorize_task(&self, description: &str) -> String {
        let desc_lower = description.to_lowercase();

        let coding_keywords = ["code", "implement", "function", "class", "bug", "fix", "test"];
        let research_keywords = ["research", "paper", "literature", "study", "analyze"];
        let review_keywords = ["review", "approve", "check", "audit", "verify"];

        if coding_keywords.iter().any(|kw| desc_lower.contains(kw)) {
            "coder".to_string()
        } else if research_keywords.iter().any(|kw| desc_lower.contains(kw)) {
            "researcher".to_string()
        } else if review_keywords.iter().any(|kw| desc_lower.contains(kw)) {
            "reviewer".to_string()
        } else {
            "general".to_string()
        }
    }
}
