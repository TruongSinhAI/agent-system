use anyhow::Result;
use std::sync::{Arc, Mutex};

mod core;
mod agents;
mod llm;
mod utils;
mod telegram;
mod dashboard;
mod cli;
mod autonomous;

fn main() -> Result<()> {
    let args: Vec<String> = std::env::args().collect();
    
    if args.len() > 1 && args[1] == "telegram" {
        run_telegram_bot()?;
    } else if args.len() > 1 && args[1] == "dashboard" {
        run_dashboard()?;
    } else {
        cli::commands::run_cli()?;
    }
    
    Ok(())
}

fn run_dashboard() -> Result<()> {
    println!("Starting dashboard server on port 8080...");
    let server = dashboard::server::DashboardServer::new("logs/tasks.db", 9090);
    server.start()?;
    Ok(())
}

fn run_telegram_bot() -> Result<()> {
    println!("Agent System v0.3.0 - Telegram Bot Mode");
    println!("Listening for commands from Telegram...\n");

    let bot_token = std::env::var("TELEGRAM_BOT_TOKEN")
        .expect("TELEGRAM_BOT_TOKEN must be set");
    
    let chat_id: i64 = std::env::var("TELEGRAM_CHAT_ID")
        .expect("TELEGRAM_CHAT_ID must be set")
        .parse()
        .expect("TELEGRAM_CHAT_ID must be a valid number");

    println!("✅ Bot token configured");
    println!("✅ Chat ID: {}\n", chat_id);

    let bot = telegram::bot::TelegramBot::new(&bot_token);

    let config = utils::config::SystemConfig::load("config/system_prompts.yaml")
        .unwrap_or_else(|_| {
            println!("Warning: Could not load system_prompts.yaml, using defaults");
            utils::config::SystemConfig::default_config()
        });
    let llm_client = llm::providers::get_default_provider()
        .unwrap_or_else(|| {
            println!("Warning: No LLM provider configured, using mock responses");
            llm::client::LlmClient::new_ollama("http://localhost:11434")
        });

    let orchestrator = Arc::new(Mutex::new(
        core::orchestrator::AgentOrchestrator::new_with_config(&config, llm_client)?
    ));

    {
        let mut orch = orchestrator.lock().unwrap();
        orch.register_agent("coder", Arc::new(agents::coder::CoderAgent::new()));
        orch.register_agent("researcher", Arc::new(agents::researcher::ResearcherAgent::new()));
        orch.register_agent("reviewer", Arc::new(agents::reviewer::ReviewerAgent::new()));
    }

    println!("🤖 Telegram bot listening for commands...\n");
    println!("Available commands:");
    println!("  /status - Show system status");
    println!("  /add_task <description> - Add a new task");
    println!("  /list_tasks - List pending tasks");
    println!("  /approve <task_id> - Approve a task");
    println!("  /reject <task_id> <reason> - Reject a task");
    println!("\nPress Ctrl+C to stop\n");

    let mut offset: Option<i64> = None;
    
    loop {
        match bot.get_updates(offset) {
            Ok(updates) => {
                for update in updates {
                    offset = Some(update.update_id + 1);
                    
                    let text = &update.text;
                    if !text.is_empty() {
                        println!("📨 Received from {}: {}", update.from.first_name, text);
                        
                        match bot.parse_command(text) {
                            Some(cmd) => {
                                handle_telegram_command(&bot, chat_id, cmd, &orchestrator)?;
                            }
                            None => {
                                bot.send_message(chat_id, "❓ Unknown command. Try /status, /add_task, /list_tasks, /approve, /reject")?;
                            }
                        }
                    }
                }
            }
            Err(e) => {
                eprintln!("Error getting updates: {}", e);
                std::thread::sleep(std::time::Duration::from_secs(5));
            }
        }

        std::thread::sleep(std::time::Duration::from_secs(2));
    }
}

fn handle_telegram_command(
    bot: &telegram::bot::TelegramBot,
    chat_id: i64,
    cmd: telegram::bot::Command,
    orchestrator: &Arc<Mutex<core::orchestrator::AgentOrchestrator>>,
) -> Result<()> {
    match cmd {
        telegram::bot::Command::Status => {
            let orch = orchestrator.lock().unwrap();
            let status = orch.get_status();
            let status_str = serde_json::to_string_pretty(&status)?;
            bot.send_message(chat_id, &format!("📊 System Status:
{}", status_str))?;
        }
        
        telegram::bot::Command::AddTask { description } => {
            let mut orch = orchestrator.lock().unwrap();
            let task_id = orch.task_store.add_task(&description, "telegram", "normal")?;
            bot.send_message(chat_id, &format!("✅ Task added! ID: {}\nDescription: {}", task_id, description))?;
        }
        
        telegram::bot::Command::Approve { task_id } => {
            let mut orch = orchestrator.lock().unwrap();
            orch.task_store.approve_task(task_id, "telegram")?;
            bot.send_message(chat_id, &format!("✅ Task {} approved!", task_id))?;
        }
        
        telegram::bot::Command::Reject { task_id, reason } => {
            let mut orch = orchestrator.lock().unwrap();
            orch.task_store.reject_task(task_id, &reason)?;
            bot.send_message(chat_id, &format!("❌ Task {} rejected. Reason: {}", task_id, reason))?;
        }
        
        telegram::bot::Command::Details { task_id } => {
            bot.send_message(chat_id, &format!("📋 Task {} details coming soon...", task_id))?;
        }
    }
    
    Ok(())
}
