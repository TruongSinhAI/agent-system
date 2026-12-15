use anyhow::Result;
use rusqlite::{Connection, params};
use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Task {
    pub id: i64,
    pub description: String,
    pub source: String,
    pub priority: String,
    pub status: String,
    pub created_at: String,
    pub approved_by: Option<String>,
    pub completed_at: Option<String>,
    pub eval_score: Option<f64>,
}

pub struct TaskStore {
    conn: Connection,
}

impl TaskStore {
    pub fn new(db_path: &str) -> Result<Self> {
        let conn = Connection::open(db_path)?;

        conn.execute(
            "CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                description TEXT NOT NULL,
                source TEXT DEFAULT 'user',
                priority TEXT DEFAULT 'normal',
                status TEXT DEFAULT 'pending',
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                approved_by TEXT,
                completed_at DATETIME,
                eval_score REAL
            )",
            [],
        )?;

        Ok(Self { conn })
    }

    pub fn add_task(&mut self, description: &str, source: &str, priority: &str) -> Result<i64> {
        self.conn.execute(
            "INSERT INTO tasks (description, source, priority) VALUES (?1, ?2, ?3)",
            params![description, source, priority],
        )?;

        Ok(self.conn.last_insert_rowid())
    }

    pub fn get_pending_tasks(&self) -> Result<Vec<Task>> {
        let mut stmt = self.conn.prepare(
            "SELECT id, description, source, priority, status, created_at, approved_by, completed_at, eval_score 
             FROM tasks WHERE status = 'pending' ORDER BY created_at",
        )?;

        let tasks = stmt.query_map([], |row| {
            Ok(Task {
                id: row.get(0)?,
                description: row.get(1)?,
                source: row.get(2)?,
                priority: row.get(3)?,
                status: row.get(4)?,
                created_at: row.get(5)?,
                approved_by: row.get(6)?,
                completed_at: row.get(7)?,
                eval_score: row.get(8)?,
            })
        })?;

        let mut result = Vec::new();
        for task in tasks {
            result.push(task?);
        }

        Ok(result)
    }

    pub fn approve_task(&mut self, task_id: i64, approver: &str) -> Result<()> {
        self.conn.execute(
            "UPDATE tasks SET status = 'approved', approved_by = ?1 WHERE id = ?2",
            params![approver, task_id],
        )?;

        Ok(())
    }

    pub fn start_task(&mut self, task_id: i64) -> Result<()> {
        self.conn.execute(
            "UPDATE tasks SET status = 'in_progress' WHERE id = ?1",
            params![task_id],
        )?;
        Ok(())
    }

    pub fn get_in_progress_tasks(&self) -> Result<Vec<Task>> {
        let mut stmt = self.conn.prepare(
            "SELECT id, description, source, priority, status, created_at, approved_by, completed_at, eval_score 
             FROM tasks WHERE status = 'in_progress' ORDER BY created_at",
        )?;

        let tasks = stmt.query_map([], |row| {
            Ok(Task {
                id: row.get(0)?,
                description: row.get(1)?,
                source: row.get(2)?,
                priority: row.get(3)?,
                status: row.get(4)?,
                created_at: row.get(5)?,
                approved_by: row.get(6)?,
                completed_at: row.get(7)?,
                eval_score: row.get(8)?,
            })
        })?.filter_map(|r| r.ok()).collect();

        Ok(tasks)
    }

    pub fn get_approved_tasks(&self) -> Result<Vec<Task>> {
        let mut stmt = self.conn.prepare(
            "SELECT id, description, source, priority, status, created_at, approved_by, completed_at, eval_score 
             FROM tasks WHERE status = 'approved' ORDER BY created_at",
        )?;

        let tasks = stmt.query_map([], |row| {
            Ok(Task {
                id: row.get(0)?,
                description: row.get(1)?,
                source: row.get(2)?,
                priority: row.get(3)?,
                status: row.get(4)?,
                created_at: row.get(5)?,
                approved_by: row.get(6)?,
                completed_at: row.get(7)?,
                eval_score: row.get(8)?,
            })
        })?.filter_map(|r| r.ok()).collect();

        Ok(tasks)
    }

    pub fn reject_task(&mut self, task_id: i64, reason: &str) -> Result<()> {
        self.conn.execute(
            "UPDATE tasks SET status = 'rejected' WHERE id = ?1",
            params![task_id],
        )?;

        Ok(())
    }

    pub fn complete_task(&mut self, task_id: i64, eval_score: f64) -> Result<()> {
        self.conn.execute(
            "UPDATE tasks SET status = 'completed', completed_at = CURRENT_TIMESTAMP, eval_score = ?1 WHERE id = ?2",
            params![eval_score, task_id],
        )?;

        Ok(())
    }

    pub fn get_tasks_needing_review(&self) -> Result<Vec<Task>> {
        let mut stmt = self.conn.prepare(
            "SELECT id, description, source, priority, status, created_at, approved_by, completed_at, eval_score 
             FROM tasks WHERE status = 'pending' AND priority = 'high' ORDER BY created_at",
        )?;

        let tasks = stmt.query_map([], |row| {
            Ok(Task {
                id: row.get(0)?,
                description: row.get(1)?,
                source: row.get(2)?,
                priority: row.get(3)?,
                status: row.get(4)?,
                created_at: row.get(5)?,
                approved_by: row.get(6)?,
                completed_at: row.get(7)?,
                eval_score: row.get(8)?,
            })
        })?;

        let mut result = Vec::new();
        for task in tasks {
            result.push(task?);
        }

        Ok(result)
    }
}
