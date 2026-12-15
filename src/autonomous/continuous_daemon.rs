use anyhow::Result;
use crate::llm::client::LlmClient;
use crate::core::task_store::TaskStore;
use crate::core::knowledge_builder::KnowledgeBuilder;
use crate::autonomous::research_loop::ResearchLoop;
use crate::core::real_enhancement_agent::RealEnhancementAgent;
use crate::core::orchestrator::AgentOrchestrator;

pub struct ContinuousDaemon {
    llm_client: LlmClient,
    research_loop: ResearchLoop,
    enhancement_agent: RealEnhancementAgent,
    knowledge_builder: KnowledgeBuilder,
}

impl ContinuousDaemon {
    pub fn new(llm_client: LlmClient) -> Result<Self> {
        Ok(Self {
            llm_client: llm_client.clone(),
            research_loop: ResearchLoop::new(llm_client.clone())?,
            enhancement_agent: RealEnhancementAgent::new(".", llm_client.clone())?,
            knowledge_builder: KnowledgeBuilder::new("logs/knowledge")?,
        })
    }

    pub fn run_forever(&mut self) -> Result<()> {
        println!("Starting continuous daemon (research + enhance loop)...");
        
        let mut cycle = 0;
        loop {
            cycle += 1;
            println!("\n=== Continuous Cycle #{} ===", cycle);
            
            // Phase 1: Research
            println!("Phase 1: Research");
            match self.research_loop.run_single_cycle() {
                Ok(_) => println!("Research completed"),
                Err(e) => eprintln!("Research failed: {}", e),
            }
            
            // Phase 2: Enhancement (apply learnings)
            println!("Phase 2: Enhancement");
            match self.enhancement_agent.run_real_enhancement() {
                Ok(proposals) => {
                    println!("Enhancement completed: {} improvements applied", proposals.len());
                    for p in &proposals {
                        println!("  - {}: {}", p.improvement_type, p.target_file);
                    }
                }
                Err(e) => eprintln!("Enhancement failed: {}", e),
            }
            
            // Phase 3: Process any pending tasks
            println!("Phase 3: Task Processing");
            match self.process_pending_tasks() {
                Ok(count) => println!("Processed {} tasks", count),
                Err(e) => eprintln!("Task processing failed: {}", e),
            }
            
            println!("Cycle {} complete. Waiting 1 minute...\n", cycle);
            std::thread::sleep(std::time::Duration::from_secs(60));
        }
    }

    fn process_pending_tasks(&self) -> Result<usize> {
        let mut task_store = TaskStore::new("logs/tasks.db")?;
        let pending = task_store.get_pending_tasks()?;
        
        if pending.is_empty() {
            return Ok(0);
        }
        
        // Auto-approve and execute high-priority tasks from research_loop
        let mut approved_count = 0;
        for task in pending {
            if task.source == "research_loop" && task.priority == "high" {
                task_store.approve_task(task.id, "auto_research")?;
                approved_count += 1;
                
                // Execute the task immediately after approval
                let mut orchestrator = AgentOrchestrator::new()?;
                match orchestrator.process_next_task() {
                    Ok(_) => println!("Executed approved task {}", task.id),
                    Err(e) => eprintln!("Failed to execute task {}: {}", task.id, e),
                }
            }
        }
        
        Ok(approved_count)
    }
}