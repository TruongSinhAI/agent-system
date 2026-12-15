use serde::{Deserialize, Serialize};
use std::fs;
use std::path::Path;

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct LedgerEntry {
    pub kind: String,
    pub label: String,
    pub cost_usd: f64,
    pub cached: bool,
    pub attempts: u32,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct HarnessLedger {
    pub mode: String,
    pub task_id: String,
    pub k: u32,
    pub entries: Vec<LedgerEntry>,
}

impl HarnessLedger {
    pub fn new(mode: &str, task_id: &str, k: u32) -> Self {
        Self {
            mode: mode.to_string(),
            task_id: task_id.to_string(),
            k,
            entries: Vec::new(),
        }
    }

    pub fn expected_rollouts(&self) -> usize {
        4 * self.k as usize
    }

    pub fn expected_sessions(&self) -> usize {
        3 * self.k as usize
    }

    pub fn record_rollout(&mut self, label: &str, cost_usd: f64, cached: bool) {
        self.entries.push(LedgerEntry {
            kind: "rollout".to_string(),
            label: label.to_string(),
            cost_usd,
            cached,
            attempts: 1,
        });
    }

    pub fn record_session(&mut self, label: &str, cost_usd: f64, cached: bool) {
        self.entries.push(LedgerEntry {
            kind: "session".to_string(),
            label: label.to_string(),
            cost_usd,
            cached,
            attempts: 1,
        });
    }

    pub fn total_cost(&self) -> f64 {
        self.entries.iter().map(|e| e.cost_usd).sum()
    }

    pub fn save(&self, path: &str) -> anyhow::Result<()> {
        if let Some(parent) = Path::new(path).parent() {
            fs::create_dir_all(parent)?;
        }
        fs::write(path, serde_json::to_string_pretty(self)?)?;
        Ok(())
    }
}
