mod agents;
mod core;
mod utils;

use anyhow::Result;
use std::sync::{Arc, Mutex};

fn main() -> Result<()> {
    println!("Agent System starting...");

    let orchestrator = Arc::new(Mutex::new(core::orchestrator::AgentOrchestrator::new()?));

    // Register agents
    {
        let mut orch = orchestrator.lock().unwrap();
        orch.register_agent("coder", Arc::new(agents::coder::CoderAgent::new()));
        orch.register_agent("researcher", Arc::new(agents::researcher::ResearcherAgent::new()));
        orch.register_agent("reviewer", Arc::new(agents::reviewer::ReviewerAgent::new()));
    }

    // Main loop
    loop {
        {
            let mut orch = orchestrator.lock().unwrap();
            if let Err(e) = orch.process_next_task() {
                eprintln!("Orchestrator error: {}", e);
            }
        }

        std::thread::sleep(std::time::Duration::from_secs(1));

        // Print status every 60 seconds
        static mut COUNTER: u32 = 0;
        unsafe {
            COUNTER += 1;
            if COUNTER % 60 == 0 {
                let orch = orchestrator.lock().unwrap();
                let status = orch.get_status();
                println!("Status: {}", serde_json::to_string_pretty(&status)?);
            }
        }
    }
}
