mod agents;
mod core;
mod utils;
mod llm;
mod scheduler;
mod telegram;
mod cli;

use anyhow::Result;
use std::sync::{Arc, Mutex};
use clap::Parser;

fn main() -> Result<()> {
    // Parse CLI arguments
    let cli = cli::Cli::parse();

    match cli.command {
        Some(cli::Commands::Run) => {
            run_orchestrator()?;
        }
        Some(cmd) => {
            cli::commands::run_cli_with_command(cmd)?;
        }
        None => {
            // Default: run orchestrator
            run_orchestrator()?;
        }
    }

    Ok(())
}

fn run_orchestrator() -> Result<()> {
    println!("Agent System v0.2.0 starting...");

    // Load configuration
    let config = utils::config::SystemConfig::default_config();

    // Initialize LLM client
    let llm_client = llm::providers::get_default_provider()
        .unwrap_or_else(|| {
            println!("Warning: No LLM provider configured, using mock responses");
            llm::client::LlmClient::new_ollama("http://localhost:11434")
        });

    // Initialize orchestrator
    let orchestrator = Arc::new(Mutex::new(
        core::orchestrator::AgentOrchestrator::new_with_config(&config, llm_client)?
    ));

    // Register agents
    {
        let mut orch = orchestrator.lock().unwrap();
        orch.register_agent("coder", Arc::new(agents::coder::CoderAgent::new()));
        orch.register_agent("researcher", Arc::new(agents::researcher::ResearcherAgent::new()));
        orch.register_agent("reviewer", Arc::new(agents::reviewer::ReviewerAgent::new()));
    }

    // Initialize scheduler
    let scheduler = scheduler::tasks::Scheduler::new(
        config.scheduler.daily_review_hour,
        config.scheduler.enhancement_hour,
        config.scheduler.weekly_check_day,
    );

    println!("Orchestrator started. Processing tasks...");

    // Main loop
    let mut counter = 0u32;
    loop {
        {
            let mut orch = orchestrator.lock().unwrap();
            if let Err(e) = orch.process_next_task() {
                eprintln!("Orchestrator error: {}", e);
            }
        }

        // Check scheduler every minute
        if counter % 60 == 0 {
            if scheduler.should_run_daily_review() {
                println!("Running daily review...");
                // Trigger daily review
            }

            if scheduler.should_run_enhancement() {
                println!("Running enhancement analysis...");
                // Trigger enhancement
            }

            if scheduler.should_run_weekly_check() {
                println!("Running weekly check...");
                // Trigger weekly check
            }
        }

        std::thread::sleep(std::time::Duration::from_secs(1));
        counter += 1;

        // Print status every 5 minutes
        if counter % 300 == 0 {
            let orch = orchestrator.lock().unwrap();
            let status = orch.get_status();
            println!("Status: {}", serde_json::to_string_pretty(&status)?);
        }
    }
}
