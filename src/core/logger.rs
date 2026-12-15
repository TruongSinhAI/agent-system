use anyhow::Result;
use rusqlite::{Connection, params};
use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ActionLog {
    pub id: i64,
    pub timestamp: String,
    pub task_id: Option<i64>,
    pub agent_type: String,
    pub action: String,
    pub outcome: String,
    pub duration_ms: Option<i64>,
    pub error_traceback: Option<String>,
    pub eval_score: Option<f64>,
    pub feedback: Option<String>,
}

pub struct ActionLogger {
    conn: Connection,
}

impl ActionLogger {
    pub fn new(db_path: &str) -> Result<Self> {
        let conn = Connection::open(db_path)?;

        conn.execute(
            "CREATE TABLE IF NOT EXISTS actions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
                task_id INTEGER,
                agent_type TEXT NOT NULL,
                action TEXT NOT NULL,
                outcome TEXT DEFAULT 'success',
                duration_ms INTEGER,
                error_traceback TEXT,
                eval_score REAL,
                feedback TEXT
            )",
            [],
        )?;

        Ok(Self { conn })
    }

    pub fn log_action(
        &mut self,
        agent_type: &str,
        action: &str,
        task_id: Option<i64>,
        outcome: &str,
        duration_ms: Option<i64>,
        error_traceback: Option<&str>,
        eval_score: Option<f64>,
        feedback: Option<&str>,
    ) -> Result<i64> {
        self.conn.execute(
            "INSERT INTO actions (task_id, agent_type, action, outcome, duration_ms, error_traceback, eval_score, feedback) 
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8)",
            params![task_id, agent_type, action, outcome, duration_ms, error_traceback, eval_score, feedback],
        )?;

        Ok(self.conn.last_insert_rowid())
    }

    pub fn get_daily_logs(&self, date: &str) -> Result<Vec<ActionLog>> {
        let mut stmt = self.conn.prepare(
            "SELECT id, timestamp, task_id, agent_type, action, outcome, duration_ms, error_traceback, eval_score, feedback 
             FROM actions WHERE DATE(timestamp) = ?1 ORDER BY timestamp",
        )?;

        let logs = stmt.query_map(params![date], |row| {
            Ok(ActionLog {
                id: row.get(0)?,
                timestamp: row.get(1)?,
                task_id: row.get(2)?,
                agent_type: row.get(3)?,
                action: row.get(4)?,
                outcome: row.get(5)?,
                duration_ms: row.get(6)?,
                error_traceback: row.get(7)?,
                eval_score: row.get(8)?,
                feedback: row.get(9)?,
            })
        })?;

        let mut result = Vec::new();
        for log in logs {
            result.push(log?);
        }

        Ok(result)
    }

    pub fn get_failed_tasks(&self, days: i64) -> Result<Vec<ActionLog>> {
        let mut stmt = self.conn.prepare(
            "SELECT id, timestamp, task_id, agent_type, action, outcome, duration_ms, error_traceback, eval_score, feedback 
             FROM actions 
             WHERE outcome = 'fail' 
             AND timestamp >= DATE('now', '-' || ?1 || ' days')
             ORDER BY timestamp DESC",
        )?;

        let logs = stmt.query_map(params![days], |row| {
            Ok(ActionLog {
                id: row.get(0)?,
                timestamp: row.get(1)?,
                task_id: row.get(2)?,
                agent_type: row.get(3)?,
                action: row.get(4)?,
                outcome: row.get(5)?,
                duration_ms: row.get(6)?,
                error_traceback: row.get(7)?,
                eval_score: row.get(8)?,
                feedback: row.get(9)?,
            })
        })?;

        let mut result = Vec::new();
        for log in logs {
            result.push(log?);
        }

        Ok(result)
    }
}
