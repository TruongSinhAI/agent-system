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

    /// Run continuous research loop (infinite)
    ResearchLoop,

    /// Run continuous daemon (research + enhance + process tasks, 24/7)
    ContinuousDaemon,

    /// Run real enhancement with LLM analysis and actual file changes
    RealEnhance,

    /// Test web search functionality
    TestSearch,

    /// Test GitHub search functionality  
    TestGithubSearch,

    /// Run Harness2-style refinement on a task with contrastive evaluation
    HarnessRefine {
        /// Task description to refine harness for
        task: String,
        /// Base harness to start from
        #[arg(long, default_value = "You are a coding agent. Write code, test it, report success.")]
        base: String,
    },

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
            let config = crate::utils::config::SystemConfig::load("config/system_prompts.yaml")
                .unwrap_or_else(|_| crate::utils::config::SystemConfig::default_config());
            let llm_client = crate::llm::providers::get_default_provider()
                .unwrap_or_else(|| crate::llm::client::LlmClient::new_ollama("http://localhost:11434"));
            
            let mut orchestrator = crate::core::orchestrator::AgentOrchestrator::new_with_config(&config, llm_client)?;
            
            println!("Processing tasks...");
            orchestrator.process_next_task()?;
            println!("Done!");
            Ok(())
        }
        Some(Commands::Autonomous) => {
            println!("Starting autonomous mode...");
            
            let config = crate::utils::config::SystemConfig::load("config/system_prompts.yaml")
                .unwrap_or_else(|_| crate::utils::config::SystemConfig::default_config());
            let llm_client = crate::llm::providers::get_default_provider()
                .unwrap_or_else(|| crate::llm::client::LlmClient::new_ollama("http://localhost:11434"));
            
            let reflection_engine = crate::autonomous::self_reflection::SelfReflectionEngine::new(llm_client.clone())?;
            let goal_generator = crate::autonomous::goal_generator::GoalGenerator::new(llm_client.clone());
            let task_autogenerator = crate::autonomous::task_autogenerator::TaskAutoGenerator::new(llm_client.clone())?;
            
            println!("Running autonomous cycle...");
            
            let reflection = reflection_engine.reflect()?;
            println!("Reflection: {} strengths, {} weaknesses", reflection.strengths.len(), reflection.weaknesses.len());
            
            let goals = goal_generator.generate_goals(&reflection)?;
            println!("Generated {} goals", goals.len());
            
            for goal in &goals {
                let tasks = task_autogenerator.generate_tasks_from_goal(goal)?;
                println!("Goal '{}' -> {} tasks", goal.title, tasks.len());
                
                let mut store = crate::core::task_store::TaskStore::new("logs/tasks.db")?;
                for task_desc in tasks {
                    store.add_task(&task_desc, "autonomous", "normal")?;
                }
            }
            
            println!("Autonomous cycle complete!");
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
            let target_date = date.unwrap_or_else(|| {
                (chrono::Utc::now() - chrono::Duration::days(1)).format("%Y-%m-%d").to_string()
            });
            println!("Running enhancement analysis for: {}", target_date);
            
            let mut agent = crate::core::enhancement_agent::EnhancementAgent::new(".")?;
            let _summary = agent.run_daily_enhancement(&target_date)?;
            println!("Enhancement complete!");
            Ok(())
        }
        Some(Commands::KnowledgeStats) => {
            println!("Showing knowledge base stats...");
            Ok(())
        }
        Some(Commands::ResearchLoop) => {
            println!("Starting continuous research loop...");
            let llm_client = crate::llm::providers::get_default_provider()
                .unwrap_or_else(|| crate::llm::client::LlmClient::new_ollama("http://localhost:11434"));
            
            let mut research_loop = crate::autonomous::research_loop::ResearchLoop::new(llm_client)?;
            research_loop.run_continuous_research()?;
            Ok(())
        }
        Some(Commands::ContinuousDaemon) => {
            println!("Starting continuous daemon (24/7 research + enhance)...");
            let llm_client = crate::llm::providers::get_default_provider()
                .unwrap_or_else(|| crate::llm::client::LlmClient::new_ollama("http://localhost:11434"));
            
            let mut daemon = crate::autonomous::continuous_daemon::ContinuousDaemon::new(llm_client)?;
            daemon.run_forever()?;
            Ok(())
        }
        Some(Commands::RealEnhance) => {
            println!("Running REAL enhancement analysis...");
            let llm_client = crate::llm::providers::get_default_provider()
                .unwrap_or_else(|| crate::llm::client::LlmClient::new_ollama("http://localhost:11434"));
            
            let mut agent = crate::core::real_enhancement_agent::RealEnhancementAgent::new(".", llm_client)?;
            let proposals = agent.run_real_enhancement()?;
            
            println!("Applied {} improvements", proposals.len());
            for p in &proposals {
                println!("  - {}: {}", p.improvement_type, p.target_file);
            }
            Ok(())
        }
        Some(Commands::TestSearch) => {
            test_web_search()
        }
        Some(Commands::TestGithubSearch) => {
            test_github_search()
        }
        Some(Commands::HarnessRefine { task, base }) => {
            let llm_client = crate::llm::providers::get_default_provider()
                .unwrap_or_else(|| crate::llm::client::LlmClient::new_ollama("http://localhost:11434"));
            
            let mut agent = crate::core::real_enhancement_agent::RealEnhancementAgent::new(".", llm_client)?;
            let refined = agent.run_harness_refinement(&task, &base)?;
            
            println!("
=== REFINED HARNESS ===");
            println!("{}", refined);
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
        Commands::ResearchLoop => {
            println!("Starting continuous research loop...");
            let llm_client = crate::llm::providers::get_default_provider()
                .unwrap_or_else(|| crate::llm::client::LlmClient::new_ollama("http://localhost:11434"));
            
            let mut research_loop = crate::autonomous::research_loop::ResearchLoop::new(llm_client)?;
            research_loop.run_continuous_research()?;
            Ok(())
        }
        Commands::ContinuousDaemon => {
            println!("Starting continuous daemon (24/7 research + enhance)...");
            let llm_client = crate::llm::providers::get_default_provider()
                .unwrap_or_else(|| crate::llm::client::LlmClient::new_ollama("http://localhost:11434"));
            
            let mut daemon = crate::autonomous::continuous_daemon::ContinuousDaemon::new(llm_client)?;
            daemon.run_forever()?;
            Ok(())
        }
        Commands::RealEnhance => {
            println!("Running REAL enhancement analysis...");
            let llm_client = crate::llm::providers::get_default_provider()
                .unwrap_or_else(|| crate::llm::client::LlmClient::new_ollama("http://localhost:11434"));
            
            let mut agent = crate::core::real_enhancement_agent::RealEnhancementAgent::new(".", llm_client)?;
            let proposals = agent.run_real_enhancement()?;
            
            println!("Applied {} improvements", proposals.len());
            for p in &proposals {
                println!("  - {}: {}", p.improvement_type, p.target_file);
            }
            Ok(())
        }
        Commands::TestSearch => {
            test_web_search()
        }
        Commands::TestGithubSearch => {
            test_github_search()
        }
        Commands::HarnessRefine { task, base } => {
            let llm_client = crate::llm::providers::get_default_provider()
                .unwrap_or_else(|| crate::llm::client::LlmClient::new_ollama("http://localhost:11434"));
            
            let mut agent = crate::core::real_enhancement_agent::RealEnhancementAgent::new(".", llm_client)?;
            let refined = agent.run_harness_refinement(&task, &base)?;
            
            println!("
=== REFINED HARNESS ===");
            println!("{}", refined);
            Ok(())
        }
    }
}

pub fn test_web_search() -> anyhow::Result<()> {
    use crate::utils::web_searcher::WebSearcher;
    
    println!("Testing web search...");
    let searcher = WebSearcher::new("logs/search_cache")?;
    
    let results = searcher.search_web("Rust async programming best practices", 3)?;
    
    for result in &results {
        println!("Title: {}", result.title);
        println!("URL: {}", result.url);
        println!("Snippet: {}", result.snippet);
        println!("---");
    }
    
    println!("\nTesting Wikipedia search...");
    let wiki_results = searcher.search_wikipedia("Rust programming language", 3)?;
    
    for result in &wiki_results {
        println!("Title: {}", result.title);
        println!("URL: {}", result.url);
        println!("Snippet: {}", result.snippet);
        println!("---");
    }
    
    println!("\nTesting arxiv search...");
    let papers = searcher.search_arxiv("large language models agents", 2)?;
    
    for paper in &papers {
        println!("Title: {}", paper.title);
        println!("Authors: {:?}", paper.authors);
        println!("Abstract: {}...", &paper.abstract_text.chars().take(100).collect::<String>());
        println!("URL: {}", paper.url);
        println!("---");
    }
    
    Ok(())
}
pub fn test_github_search() -> anyhow::Result<()> {
    use crate::utils::web_searcher::WebSearcher;
    
    println!("Testing GitHub repo search...");
    let searcher = WebSearcher::new("logs/search_cache")?;
    
    let repos = searcher.search_github_repos("ai agent framework", 5)?;
    
    for repo in &repos {
        println!("Name: {}", repo.full_name);
        println!("Description: {}", repo.description);
        println!("Stars: {} | Forks: {}", repo.stars, repo.forks);
        println!("Language: {:?}", repo.language);
        println!("Topics: {:?}", repo.topics);
        println!("URL: {}", repo.url);
        println!("---");
    }
    
    if let Some(first_repo) = repos.first() {
        println!("\nFetching README for {}...", first_repo.full_name);
        match searcher.fetch_github_readme(&first_repo.full_name) {
            Ok(readme) => {
                println!("README preview (first 500 chars):");
                let preview: String = readme.chars().take(500).collect();
                println!("{}", preview);
            }
            Err(e) => println!("Failed to fetch README: {}", e),
        }
    }
    
    Ok(())
}