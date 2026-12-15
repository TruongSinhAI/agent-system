use anyhow::Result;
use serde::{Deserialize, Serialize};
use std::collections::HashMap;
use std::fs;
use std::path::Path;

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct KnowledgeEntry {
    pub id: String,
    pub timestamp: String,
    pub task_description: String,
    pub agent_type: String,
    pub outcome: String,
    pub eval_score: Option<f64>,
    pub learnings: Vec<String>,
    pub concepts: Vec<String>,
}

pub struct KnowledgeBuilder {
    kb_path: String,
    index: HashMap<String, serde_json::Value>,
}

impl KnowledgeBuilder {
    pub fn new(kb_path: &str) -> Result<Self> {
        fs::create_dir_all(kb_path)?;

        let index_file = Path::new(kb_path).join("index.json");
        let index = if index_file.exists() {
            let content = fs::read_to_string(&index_file)?;
            serde_json::from_str(&content)?
        } else {
            HashMap::new()
        };

        Ok(Self {
            kb_path: kb_path.to_string(),
            index,
        })
    }

    pub fn add_from_task(&mut self, task_id: i64, description: &str, agent_type: &str, outcome: &str, eval_score: Option<f64>) -> Result<String> {
        let entry_id = format!("task_{}_{}", task_id, chrono::Utc::now().format("%Y%m%d%H%M%S"));

        let learnings = self.extract_learnings(description, outcome);
        let concepts = self.extract_concepts(description, agent_type);

        let entry = KnowledgeEntry {
            id: entry_id.clone(),
            timestamp: chrono::Utc::now().to_rfc3339(),
            task_description: description.to_string(),
            agent_type: agent_type.to_string(),
            outcome: outcome.to_string(),
            eval_score,
            learnings,
            concepts,
        };

        let entry_file = Path::new(&self.kb_path).join(format!("{}.json", entry_id));
        fs::write(&entry_file, serde_json::to_string_pretty(&entry)?)?;

        self.index.insert(
            entry_id.clone(),
            serde_json::json!({
                "timestamp": entry.timestamp,
                "file": entry_file.to_string_lossy(),
            })
        );

        let index_file = Path::new(&self.kb_path).join("index.json");
        fs::write(&index_file, serde_json::to_string_pretty(&self.index)?)?;

        Ok(entry_id)
    }

    fn extract_learnings(&self, description: &str, outcome: &str) -> Vec<String> {
        let mut learnings = Vec::new();

        if outcome == "success" {
            learnings.push(format!("Successfully completed: {}", &description.chars().take(50).collect::<String>()));
        }

        learnings
    }

    fn extract_concepts(&self, description: &str, agent_type: &str) -> Vec<String> {
        let mut concepts = Vec::new();

        let desc_lower = description.to_lowercase();

        let concept_keywords = [
            ("coding", vec!["code", "implement", "function", "class", "bug", "fix"]),
            ("testing", vec!["test", "unittest", "pytest", "coverage"]),
            ("research", vec!["research", "paper", "literature", "study"]),
            ("review", vec!["review", "approve", "check", "audit"]),
        ];

        for (concept, keywords) in concept_keywords {
            if keywords.iter().any(|kw| desc_lower.contains(kw)) {
                concepts.push(concept.to_string());
            }
        }

        if !agent_type.is_empty() {
            concepts.push(format!("agent:{}", agent_type));
        }

        concepts
    }

    pub fn get_stats(&self) -> serde_json::Value {
        serde_json::json!({
            "total_entries": self.index.len(),
            "last_updated": chrono::Utc::now().to_rfc3339(),
        })
    }
}
