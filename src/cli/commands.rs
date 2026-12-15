use anyhow::Result;
use clap::{Parser, Subcommand};

use crate::core;

#[derive(Parser)]
#[command(name = "agent_system")]
#[command(about = "AI Agent System - Orchestrator for autonomous task execution")]
pub struct Cli {
    #[command(subcommand)]
    pub command: Option<Commands>,
}

#[derive(Subcommand)]
pub enum Commands {
    /// Run the orchestrator daemon
    Run,

    /// Run in autonomous mode (self-thinking, self-generating tasks)
    Autonomous,

    /// Add a new task to the queue
    AddTask {
        /// Task description
        description: String,

        /// Source (user/scheduled/autonomous)
        #[arg(short, long, default_value = "user")]
        source: String,

        /// Priority (low/normal/high)
        #[arg(short, long, default_value = "normal")]
        priority: String,
    },

    /// List pending tasks
    ListTasks {
        /// Filter by status (pending/approved/completed/all)
        #[arg(short, long, default_value = "pending")]
        status: String,
    },

    /// Show system status
    Status,

    /// Generate daily review report
    DailyReview {
        /// Date (YYYY-MM-DD, defaults to today)
        #[arg(short, long)]
        date: Option<String>,
    },

    /// Run enhancement analysis
    Enhance {
        /// Date to analyze (YYYY-MM-DD, defaults to yesterday)
        #[arg(short, long)]
        date: Option<String>,
    },

    /// Show knowledge base stats
    KnowledgeStats,

    /// Approve a pending task
    Approve {
        /// Task ID to approve
        task_id: i64,
    },

    /// Reject a task
    Reject {
        /// Task ID to reject
        task_id: i64,

        /// Reason for rejection
        reason: String,
    },
}

pub fn run_cli() -> Result<()> {
    let cli = Cli::parse();

    match cli.command {
        Some(Commands::Run) => {
            println!("Starting orchestrator daemon...");
            Ok(())
        }
        Some(Commands::Autonomous) => {
            println!("Starting autonomous mode...");
            Ok(())
        }
        Some(Commands::AddTask { description, source, priority }) => {
            let mut store = core::task_store::TaskStore::new("logs/tasks.db")?;
            let task_id = store.add_task(&description, &source, &priority)?;
            println!("✅ Task added! ID: {}", task_id);
            Ok(())
        }
        Some(Commands::ListTasks { status }) => {
            let store = core::task_store::TaskStore::new("logs/tasks.db")?;
            let tasks = store.get_pending_tasks()?;
            
            println!("📋 Pending Tasks:");
            for task in tasks {
                println!("  #{} [{}] {} - {}", task.id, task.status, task.priority, task.description);
            }
            Ok(())
        }
        Some(Commands::Status) => {
            println!("Showing system status...");
            Ok(())
        }
        Some(Commands::DailyReview { date }) => {
            println!("Generating daily review for: {:?}", date);
            Ok(())
        }
        Some(Commands::Enhance { date }) => {
            println!("Running enhancement analysis for: {:?}", date);
            Ok(())
        }
        Some(Commands::KnowledgeStats) => {
            println!("Showing knowledge base stats...");
            Ok(())
        }
        Some(Commands::Approve { task_id }) => {
            let mut store = core::task_store::TaskStore::new("logs/tasks.db")?;
            store.approve_task(task_id, "cli")?;
            println!("✅ Task {} approved", task_id);
            Ok(())
        }
        Some(Commands::Reject { task_id, reason }) => {
            let mut store = core::task_store::TaskStore::new("logs/tasks.db")?;
            store.reject_task(task_id, &reason)?;
            println!("❌ Task {} rejected: {}", task_id, reason);
            Ok(())
        }
        None => {
            println!("No command specified. Use --help for usage.");
            Ok(())
        }
    }
}

pub fn run_cli_with_command(command: Commands) -> Result<()> {
    match command {
        Commands::Run => {
            println!("Starting orchestrator daemon...");
            Ok(())
        }
        Commands::Autonomous => {
            println!("Starting autonomous mode...");
            Ok(())
        }
        Commands::AddTask { description, source, priority } => {
            println!("Adding task: {} (source: {}, priority: {})", description, source, priority);
            Ok(())
        }
        Commands::ListTasks { status } => {
            println!("Listing tasks with status: {}", status);
            Ok(())
        }
        Commands::Status => {
            println!("Showing system status...");
            Ok(())
        }
        Commands::DailyReview { date } => {
            println!("Generating daily review for: {:?}", date);
            Ok(())
        }
        Commands::Enhance { date } => {
            println!("Running enhancement analysis for: {:?}", date);
            Ok(())
        }
        Commands::KnowledgeStats => {
            println!("Showing knowledge base stats...");
            Ok(())
        }
        Commands::Approve { task_id } => {
            let mut store = core::task_store::TaskStore::new("logs/tasks.db")?;
            store.approve_task(task_id, "cli")?;
            println!("✅ Task {} approved", task_id);
            Ok(())
        }
        Commands::Reject { task_id, reason } => {
            let mut store = core::task_store::TaskStore::new("logs/tasks.db")?;
            store.reject_task(task_id, &reason)?;
            println!("❌ Task {} rejected: {}", task_id, reason);
            Ok(())
        }
    }
}
