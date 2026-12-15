use anyhow::Result;
use crate::llm::client::LlmClient;
use serde_json::{json, Value};
use std::sync::{Arc, Mutex};
use std::thread;

pub struct ProposeProbeCompose {
    llm_client: LlmClient,
}

#[derive(Debug, Clone)]
pub struct HarnessProposal {
    pub dimension: String,
    pub edit_description: String,
    pub expected_effect: String,
}

#[derive(Debug, Clone)]
pub struct ProbeResult {
    pub proposal: HarnessProposal,
    pub observed_effect: String,
    pub success: bool,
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

    pub fn probe_parallel(&self, proposals: &[HarnessProposal], task_description: &str) -> Vec<ProbeResult> {
        let results: Arc<Mutex<Vec<ProbeResult>>> = Arc::new(Mutex::new(Vec::new()));
        let mut handles = Vec::new();

        for proposal in proposals.iter() {
            let prop = proposal.clone();
            let task = task_description.to_string();
            let client = self.llm_client.clone();
            let res: Arc<Mutex<Vec<ProbeResult>>> = results.clone();

            let handle = thread::spawn(move || {
                let ppc = ProposeProbeCompose { llm_client: client };
                match ppc.probe(&prop, &task) {
                    Ok(observed) => {
                        let success = observed.to_lowercase().contains("improv") 
                            || observed.to_lowercase().contains("better")
                            || observed.to_lowercase().contains("positive")
                            || observed.to_lowercase().contains("success");
                        res.lock().unwrap().push(ProbeResult {
                            proposal: prop,
                            observed_effect: observed,
                            success,
                        });
                    }
                    Err(e) => {
                        res.lock().unwrap().push(ProbeResult {
                            proposal: prop,
                            observed_effect: format!("Error: {}", e),
                            success: false,
                        });
                    }
                }
            });
            handles.push(handle);
        }

        for handle in handles {
            let _ = handle.join();
        }

        let final_results = results.lock().unwrap().clone();
        final_results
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

    pub fn compose_from_probes(&self, probe_results: &[ProbeResult], base_harness: &str) -> Result<String> {
        let successful: Vec<&ProbeResult> = probe_results.iter().filter(|r| r.success).collect();
        
        if successful.is_empty() {
            return Ok(base_harness.to_string());
        }

        let mut context = String::from("BASE HARNESS:\n");
        context.push_str(base_harness);
        context.push_str("\n\nSUCCESSFUL EDITS (probe-verified):\n");
        
        for r in &successful {
            context.push_str(&format!("\n- {} edit: {}\n  Observed: {}\n",
                r.proposal.dimension, r.proposal.edit_description, r.observed_effect));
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

    pub fn run_full_cycle(&self, task_description: &str, base_harness: &str) -> Result<String> {
        let proposals = self.propose(task_description, base_harness)?;
        
        if proposals.is_empty() {
            return Ok(base_harness.to_string());
        }

        let probe_results = self.probe_parallel(&proposals, task_description);
        
        let composed = self.compose_from_probes(&probe_results, base_harness)?;
        
        Ok(composed)
    }
}