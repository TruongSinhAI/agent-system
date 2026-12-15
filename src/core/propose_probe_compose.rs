use anyhow::Result;
use crate::llm::client::LlmClient;
use serde_json::{json, Value};

pub struct ProposeProbeCompose {
    llm_client: LlmClient,
}

#[derive(Debug, Clone)]
pub struct HarnessProposal {
    pub dimension: String,
    pub edit_description: String,
    pub expected_effect: String,
}

impl ProposeProbeCompose {
    pub fn new(llm_client: LlmClient) -> Self {
        Self { llm_client }
    }

    pub fn propose(&self, task_description: &str, current_harness: &str) -> Result<Vec<HarnessProposal>> {
        let prompt = format!(
            r#"You are a harness editor. Given a task and its current harness, propose 2-3 specific edits that could improve performance.

TASK: {}

CURRENT HARNESS:
{}

For each proposal, specify:
1. dimension: "invariant" (always applies) or "domain" (task-specific)
2. edit_description: what to change
3. expected_effect: what should improve

Respond in JSON: {{"proposals": [{{"dimension": "...", "edit_description": "...", "expected_effect": "..."}}]}}"#,
            task_description,
            current_harness
        );

        let response = self.llm_client.simple_complete(
            "You are a precise harness editor.",
            &prompt,
            "llama3.2",
        )?;

        let json_start = response.find('{');
        let json_end = response.rfind('}');

        if let (Some(start), Some(end)) = (json_start, json_end) {
            let json_str = &response[start..=end];
            let parsed: Value = serde_json::from_str(json_str)?;
            
            let mut proposals = Vec::new();
            if let Some(props) = parsed.get("proposals").and_then(|v| v.as_array()) {
                for p in props {
                    proposals.push(HarnessProposal {
                        dimension: p.get("dimension").and_then(|v| v.as_str()).unwrap_or("domain").to_string(),
                        edit_description: p.get("edit_description").and_then(|v| v.as_str()).unwrap_or("").to_string(),
                        expected_effect: p.get("expected_effect").and_then(|v| v.as_str()).unwrap_or("").to_string(),
                    });
                }
            }
            Ok(proposals)
        } else {
            Ok(Vec::new())
        }
    }

    pub fn probe(&self, proposal: &HarnessProposal, task_description: &str) -> Result<String> {
        let prompt = format!(
            r#"Execute this harness edit on the task and report the observed effect.

EDIT: {} (dimension: {})
EXPECTED EFFECT: {}
TASK: {}

Report what actually happened vs expected."#,
            proposal.edit_description,
            proposal.dimension,
            proposal.expected_effect,
            task_description
        );

        self.llm_client.simple_complete(
            "You are a probe executor. Report observed effects.",
            &prompt,
            "llama3.2",
        )
    }

    pub fn compose(&self, proposals: &[HarnessProposal], probe_results: &[String], base_harness: &str) -> Result<String> {
        let mut context = String::from("BASE HARNESS:\n");
        context.push_str(base_harness);
        context.push_str("\n\nPROPOSALS AND PROBE RESULTS:\n");
        
        for (i, (prop, result)) in proposals.iter().zip(probe_results.iter()).enumerate() {
            context.push_str(&format!("\n{}. {} edit: {}\n   Expected: {}\n   Observed: {}\n",
                i + 1, prop.dimension, prop.edit_description, prop.expected_effect, result));
        }

        let prompt = format!(
            r#"Compose a refined harness from the base and the successful edits above. Only keep edits that showed positive observed effects.

{}

Respond with ONLY the final composed harness."#,
            context
        );

        self.llm_client.simple_complete(
            "You are a harness composer. Combine base + successful edits.",
            &prompt,
            "llama3.2",
        )
    }
}