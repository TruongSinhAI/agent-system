use agent_system::core::task_store::TaskStore;
use agent_system::core::logger::ActionLogger;
use agent_system::core::prioritizer::Prioritizer;
use agent_system::core::eval_scorer::EvalScorer;
use tempfile::TempDir;

#[test]
fn test_task_store_crud() {
    let temp_dir = TempDir::new().unwrap();
    let db_path = temp_dir.path().join("tasks.db");
    let db_str = db_path.to_str().unwrap();
    
    let mut store = TaskStore::new(db_str).unwrap();
    
    let task_id = store.add_task("Test task", "user", "high").unwrap();
    assert!(task_id > 0);
    
    let pending = store.get_pending_tasks().unwrap();
    assert_eq!(pending.len(), 1);
    assert_eq!(pending[0].description, "Test task");
    assert_eq!(pending[0].priority, "high");
    
    store.approve_task(task_id, "tester").unwrap();
    let pending_after = store.get_pending_tasks().unwrap();
    assert_eq!(pending_after.len(), 0);
}

#[test]
fn test_action_logger() {
    let temp_dir = TempDir::new().unwrap();
    let db_path = temp_dir.path().join("actions.db");
    let db_str = db_path.to_str().unwrap();
    
    let mut logger = ActionLogger::new(db_str).unwrap();
    
    logger.log_action("coder", "test action", Some(1), "success", Some(100), None, Some(8.5), Some("Good work")).unwrap();
    
    let today = chrono::Utc::now().format("%Y-%m-%d").to_string();
    let logs = logger.get_daily_logs(&today).unwrap();
    assert_eq!(logs.len(), 1);
    assert_eq!(logs[0].agent_type, "coder");
    assert_eq!(logs[0].outcome, "success");
}

#[test]
fn test_prioritizer_assess() {
    let prioritizer = Prioritizer::new();
    
    let user_high = prioritizer.assess("user", "high", "urgent task");
    let auto_low = prioritizer.assess("autonomous", "low", "routine maintenance");
    
    assert!(user_high.score > auto_low.score);
}

#[test]
fn test_eval_scorer() {
    let scorer = EvalScorer::new();
    
    let good = scorer.score_task_completion("success", Some(5000), true, "excellent");
    assert!(good.score >= 7.0);
    
    let bad = scorer.score_task_completion("failed", Some(60000), false, "poor");
    assert!(bad.score < 5.0);
}
