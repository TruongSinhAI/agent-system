use anyhow::Result;
use crate::llm::client::LlmClient;
use super::self_reflection::SelfReflectionEngine;
use super::goal_generator::GoalGenerator;
use super::task_autogenerator::TaskAutoGenerator;
use super::curiosity::CuriosityModule;

pub struct AutonomousLoop {
    reflection_engine: SelfReflectionEngine,
    goal_generator: GoalGenerator,
    task_autogenerator: TaskAutoGenerator,
    curiosity_module: CuriosityModule,
    cycle_count: u32,
}

impl AutonomousLoop {
    pub fn new(llm_client: LlmClient) -> Result<Self> {
        Ok(Self {
            reflection_engine: SelfReflectionEngine::new(llm_client.clone())?,
            goal_generator: GoalGenerator::new(llm_client.clone()),
            task_autogenerator: TaskAutoGenerator::new(llm_client.clone())?,
            curiosity_module: CuriosityModule::new(llm_client),
            cycle_count: 0,
        })
    }

    pub fn run_cycle(&mut self) -> Result<AutonomousCycleResult> {
        self.cycle_count += 1;
        println!("\n🔄 AUTONOMOUS CYCLE #{}\n", self.cycle_count);

        // Step 1: Self-reflection
        println!("Step 1: Reflecting on recent activity...");
        let reflection = self.reflection_engine.reflect()?;
        let reflection_report = self.reflection_engine.generate_reflection_report(&reflection);
        println!("{}", reflection_report);

        // Step 2: Generate goals based on reflection
        println!("Step 2: Generating goals from insights...");
        let goals = self.goal_generator.generate_goals(&reflection)?;
        let goals_formatted = self.goal_generator.format_goals(&goals);
        println!("{}", goals_formatted);

        // Step 3: Auto-create tasks from goals
        println!("Step 3: Creating actionable tasks...");
        let mut total_tasks_created = 0;
        for goal in &goals {
            match self.task_autogenerator.auto_create_tasks(goal) {
                Ok(task_ids) => {
                    total_tasks_created += task_ids.len();
                    println!("Created {} tasks for goal: {}", task_ids.len(), goal.title);
                }
                Err(e) => {
                    eprintln!("Failed to create tasks for goal '{}': {}", goal.title, e);
                }
            }
        }

        // Step 4: Curiosity exploration (every 3rd cycle)
        let mut curiosity_topics = Vec::new();
        if self.cycle_count % 3 == 0 {
            println!("Step 4: Exploring new topics...");
            let current_focus = if goals.is_empty() {
                "general system improvement".to_string()
            } else {
                format!("working on: {}", goals[0].title)
            };

            match self.curiosity_module.explore_topics(&current_focus) {
                Ok(topics) => {
                    let curiosity_formatted = self.curiosity_module.format_curiosity_topics(&topics);
                    println!("{}", curiosity_formatted);
                    curiosity_topics = topics;
                }
                Err(e) => {
                    eprintln!("Curiosity exploration failed: {}", e);
                }
            }
        }

        Ok(AutonomousCycleResult {
            cycle_number: self.cycle_count,
            reflection,
            goals,
            tasks_created: total_tasks_created,
            curiosity_topics,
        })
    }

    pub fn get_cycle_count(&self) -> u32 {
        self.cycle_count
    }
}

#[derive(Debug)]
pub struct AutonomousCycleResult {
    pub cycle_number: u32,
    pub reflection: super::self_reflection::Reflection,
    pub goals: Vec<super::goal_generator::Goal>,
    pub tasks_created: usize,
    pub curiosity_topics: Vec<super::curiosity::CuriosityTopic>,
}

impl AutonomousCycleResult {
    pub fn format_summary(&self) -> String {
        let mut summary = format!(
            "📊 AUTONOMOUS CYCLE #{} SUMMARY\n\nGoals Generated: {}\nTasks Created: {}\nCuriosity Topics: {}\n",
            self.cycle_number,
            self.goals.len(),
            self.tasks_created,
            self.curiosity_topics.len()
        );

        if !self.goals.is_empty() {
            summary.push_str("\n🎯 GOALS:\n");
            for goal in &self.goals {
                summary.push_str(&format!("  • [{}] {}\n", goal.priority.to_uppercase(), goal.title));
            }
        }

        summary
    }
}
