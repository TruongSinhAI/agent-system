use anyhow::Result;
use crate::llm::client::LlmClient;
use crate::core::task_store::TaskStore;
use crate::core::knowledge_builder::KnowledgeBuilder;

pub struct ResearchLoop {
    llm_client: LlmClient,
    task_store: TaskStore,
    knowledge_builder: KnowledgeBuilder,
}

impl ResearchLoop {
    pub fn new(llm_client: LlmClient) -> Result<Self> {
        Ok(Self {
            llm_client,
            task_store: TaskStore::new("logs/tasks.db")?,
            knowledge_builder: KnowledgeBuilder::new("logs/knowledge.db")?,
        })
    }

    pub fn run_single_cycle(&mut self) -> Result<()> {
        self.research_cycle()
    }

    pub fn run_continuous_research(&mut self) -> Result<()> {
        println!("Starting continuous research loop...");
        
        let mut cycle = 0;
        loop {
            cycle += 1;
            println!("\n=== Research Cycle #{} ===", cycle);
            
            match self.research_cycle() {
                Ok(_) => println!("Cycle {} completed successfully", cycle),
                Err(e) => eprintln!("Cycle {} failed: {}", cycle, e),
            }
            
            println!("Waiting 5 minutes before next cycle...");
            std::thread::sleep(std::time::Duration::from_secs(300));
        }
    }

    fn research_cycle(&mut self) -> Result<()> {
        let focus = self.get_current_focus()?;
        println!("Current focus: {}", focus);
        
        let topics = self.generate_research_topics(&focus)?;
        println!("Generated {} research topics", topics.len());
        
        for topic in &topics {
            println!("Researching: {}", topic);
            
            let task_id = self.task_store.add_task(
                &format!("Research: {}", topic),
                "research_loop",
                "high"
            )?;
            
            println!("Created research task #{}", task_id);
            
            let learning = self.simulate_research(&topic)?;
            self.knowledge_builder.add_from_task(
                task_id,
                &format!("Research: {}", topic),
                "researcher",
                "success",
                Some(8.0)
            )?;
            
            println!("Added learning to knowledge base: {}", learning);
        }
        
        Ok(())
    }

    fn get_current_focus(&self) -> Result<String> {
        let stats = self.knowledge_builder.get_stats();
        let total_entries = stats.get("total_entries").and_then(|v| v.as_i64()).unwrap_or(0);
        
        if total_entries == 0 {
            Ok("Getting started with autonomous agent systems".to_string())
        } else {
            Ok("Advanced autonomous agent architectures and self-improvement techniques".to_string())
        }
    }

    fn generate_research_topics(&self, focus: &str) -> Result<Vec<String>> {
        let prompt = format!(
            "You are an autonomous research agent focused on: {}\n\n\
             Generate 3 specific research topics that would advance your capabilities. \
             Each topic should be:\n\
             1. Actionable and concrete\n\
             2. Related to improving autonomous agent systems\n\
             3. Something you can research and learn from\n\n\
             Respond with just the topics, one per line.",
            focus
        );

        let response = self.llm_client.simple_complete(
            "You are a focused research agent.",
            &prompt,
            "llama3.2",
        )?;

        let topics: Vec<String> = response.lines()
            .filter(|line| !line.trim().is_empty())
            .map(|line| line.trim().to_string())
            .collect();

        Ok(topics)
    }

    fn simulate_research(&self, topic: &str) -> Result<String> {
        let prompt = format!(
            "You are researching: {}\n\n\
             Provide a concise summary of key insights and how they could improve \
             an autonomous agent system. Keep it under 200 words.",
            topic
        );

        let response = self.llm_client.simple_complete(
            "You are a research summarizer.",
            &prompt,
            "llama3.2",
        )?;

        Ok(response)
    }
}